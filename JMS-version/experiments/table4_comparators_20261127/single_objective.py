"""Matched single-objective baselines on the product-first event model."""
from dataclasses import replace
import math
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lex_campaign_20261127"))
import solver as lex


class SingleArchive(lex.Archive):
    """The second measured objective never breaks a single-objective tie."""

    def __init__(self, method, schedule, assignment, spec, checkpoint):
        if method not in ("fa_only", "fb_only"):
            raise ValueError(method)
        super().__init__("A" if method == "fa_only" else "B3", schedule, assignment, spec, checkpoint)
        self.method = method
        self.search_scope = "validated common input"
        self.registered_lower = self.global_lower
        # The inherited pool observer filters by .shortest before measuring candidates.
        # In a process-only search, every physical return time is admissible.
        if method == "fb_only":
            self.shortest = math.inf
        old = spec.get("resume_record") or {}
        if old and old.get("method") == method:
            self.global_lower = max(self.global_lower, float(old["global_lower"]))
            self.local_lower = self.global_lower
            self.initial = old["initial_metrics"]
            for field in ("spbs", "spbs_completed", "spbs_wall_seconds"):
                self.details[field] = old.get(field, self.details[field])

    def record(self, reason):
        rec = super().record(reason)
        rec.update(method=self.method, stage="A" if self.key == "cmax" else "B",
                   objective=self.key, scope=self.search_scope,
                   registered_global_lower=self.registered_lower,
                   primary_cap=self.cap if self.key == "cmax" else None,
                   cmax_cap=self.cap if self.key == "cmax" else None,
                   tie_rule="first verified incumbent at equal optimized objective")
        return rec

    def witness(self, x, sol, score_hint=None, replace_equal=False):
        model = x.model
        incumbent = self.best[2][self.key]
        if score_hint is not None:
            candidate = score_hint[0 if self.key == "cmax" else 1]
            if candidate >= incumbent - 1e-8:
                return
        try:
            schedule = x.result(solution=sol)
            replay, score = lex.verify_events(schedule)
        except (ValueError, KeyError, IndexError, StopIteration) as exc:
            raise lex.CandidateRejected(str(exc)) from exc
        if replace_equal:
            # A lift can only replace the identical physical incumbent.
            if any(abs(self.best[2][key] - score[key]) > lex.CHECK_TOL
                   for key in ("cmax", "secondary")):
                raise ValueError("Native lift changed the physical handoff")
        elif score[self.key] >= incumbent - 1e-8:
            return
        if not model.checkSol(sol, original=True, completely=True, printreason=False):
            raise lex.CandidateRejected("SCIP incumbent failed original-row validation")
        variables = model.getVars(transformed=False)
        values = {v.name: val for v in variables if (val := model.getSolVal(sol, v)) != 0.}
        schedule["cmax"] = values[x.cmax.name] = score["cmax"]
        if self.key == "secondary":
            values.update(lex.process_auxiliaries(x, schedule, score))
        polished = model.createOrigSol()
        try:
            for v in variables:
                if values.get(v.name):
                    model.setSolVal(polished, v, values[v.name])
            if (not model.checkSol(polished, original=True, completely=True, printreason=False)
                    or abs(model.getSolObjVal(polished) - score[self.key]) > lex.CHECK_TOL):
                raise lex.CandidateRejected("Physical objective differs from the checked native assignment")
        finally:
            model.freeSol(polished)
        self.best = (schedule, values, score)
        self.replay = replay
        if self.key == "cmax":
            self.shortest = score["cmax"]
        self.details["original_rows_checked"] = model.getNConss(transformed=False)
        self.publish("validated_native_start" if replace_equal else "verified_native_incumbent")


def _native(archive, deadline, cfg, *, local=False, use_policy=False):
    """Solve one native model. Only a complete domain contributes a dual bound."""
    x = lex._model(cfg, archive.spec)
    model = x.model
    try:
        if not lex._remaining(deadline):
            return
        schedule, assignment, _ = archive.best
        schedule, values = lex._start(x, schedule, assignment, deadline)
        if archive.key == "cmax":
            objective = x.cmax
            model.addCons(x.cmax <= archive.cap + lex.CAP_TOL, name="feasible_makespan_sublevel")
        else:
            if local:
                # Preserve occupancy and front labels; jointly reschedule robots, hands,
                # synchronization and priority unloads in these starting cycles.
                prefixes = ("jp_", "pj_", "jc_used_", "jc_kind_", "jc_occ_", "front_")
                for v in model.getVars(transformed=False):
                    if v.vtype() != "CONTINUOUS" and v.name.startswith(prefixes):
                        lex._fix_binary(model, v, values[v.name])
            objective = x.minimize_process_score()
            values.update(lex.process_auxiliaries(x, schedule, lex.verify_events(schedule)[1]))
        model.addCons(objective >= archive.global_lower, name="registered_single_objective_bound")
        archive.details.update(candidate_pairs=x.P, candidate_cycles=x.Q, native_dimensions=x.original_dimensions)
        lex._warm(x, schedule, values, archive)
        if archive.record("checking")["certified_global"] or not lex._remaining(deadline):
            return
        agent = None
        if use_policy:
            from component import POLICIES, policy_on_cpu
            agent, archive.details["policy"] = policy_on_cpu(model, "proposed", POLICIES["full"],
                                                              archive.spec["seed"], 1)
        observer = lex._install_observer(x, archive, track_dual=not local)
        lex._optimize(x, observer, deadline)
        status = str(model.getStatus())
        if status in ("infeasible", "unbounded", "inforunbd"):
            raise RuntimeError(f"Native search lost its checked incumbent: {status}")
        dual = model.getDualbound()
        if not local:
            if math.isfinite(dual) and not model.isInfinity(abs(dual)):
                archive.details["native_dual"] = dual
                archive.global_lower = max(archive.global_lower, dual)
                archive.local_lower = archive.global_lower
            archive.status = status
            archive.details.update(nodes=model.getNTotalNodes(), native_primal=model.getPrimalbound(),
                                   solver_seconds=model.getSolvingTime(),
                                   policy_calls=agent.get_telemetry()["callback_calls"] if agent else 0)
        else:
            archive.details["spbs"].append(dict(scope="fixed initial pairing/chamber/cycle membership/front",
                                                status=status, solver_seconds=model.getSolvingTime(),
                                                domain_dual=dual, nodes=model.getNTotalNodes()))
    finally:
        model.freeProb()


def run_native_primary(archive, deadline, *, default_scip=False):
    """Complete first-objective search for a pure or lexicographic archive."""
    if archive.key != "cmax":
        raise ValueError("Primary search requires a makespan archive")
    archive.cap = archive.shortest
    plan = lex.capacity(archive.cfg, archive.cap + lex.CAP_TOL)
    cfg = replace(archive.cfg, max_pairs=plan["pairs"], max_cycles=plan["cycles"])
    archive.details["capacity"] = plan
    archive.search_scope = "full makespan sublevel derived from current feasible return time"
    _native(archive, deadline, cfg, use_policy=not default_scip)


def run(method, schedule, assignment, spec, deadline, checkpoint=None):
    """Return (record, checked physical schedule, sparse assignment), with a monotonic deadline."""
    archive = SingleArchive(method, schedule, assignment, spec, checkpoint)
    archive.publish("validated_input")
    resume = spec.get("resume_record") or {}
    # The native tree and in-progress neighborhood cannot be restored.
    initialize = not resume and not archive.record("checking")["certified_global"]
    seconds = min(float(spec.get("spbs_seconds", 60.)), lex._remaining(deadline))
    try:
        if initialize and seconds > 0:
            if method == "fa_only":
                archive.search_scope = "five compact makespan SPBS neighborhoods"
                lex._spbs(archive, deadline)
            else:
                started = time.monotonic()
                archive.search_scope = "fixed starting structure, process score only, unrestricted return time"
                try:
                    _native(archive, min(deadline, started + seconds), lex._compact(archive.cfg, schedule),
                            local=True)
                except ValueError as exc:
                    if "Cannot lift the starting events" not in str(exc) or time.monotonic() < started + seconds - .1:
                        raise
                    archive.details["spbs_preparation_status"] = "timelimit_during_lift"
                archive.details.update(spbs_completed=True, spbs_wall_seconds=time.monotonic()-started)
                archive.publish("initial_neighborhood_finished")
        if lex._remaining(deadline) and not archive.record("checking")["certified_global"]:
            if method == "fa_only":
                run_native_primary(archive, deadline, default_scip=spec.get("default_scip", False))
            else:
                # max_pairs=max_cycles=0 instantiates the full equipment domain. The
                # model's original horizon is the only end-time limit in this search.
                archive.search_scope = "full extended process-score domain, unrestricted return time"
                _native(archive, deadline, archive.cfg)
    except MemoryError:
        archive.status = "memlimit"
    except ValueError as exc:
        if "Cannot lift the starting events" not in str(exc) or lex._remaining(deadline) > .1:
            raise
        archive.status = "timelimit_during_lift"
    reason = "global_bound_met" if archive.record("checking")["certified_global"] else archive.status
    if reason == "not_started":
        reason = "timelimit"
    return archive.publish(reason)
