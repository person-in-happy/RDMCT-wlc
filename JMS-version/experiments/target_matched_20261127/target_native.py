"""Observe native feasible solutions against a paired physical makespan target."""
from contextlib import contextmanager
from pathlib import Path
import sys
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "table4_comparators_20261127"), str(HERE.parent / "lex_campaign_20261127")]
import solver as lex
import single_objective as single
from lex_control import _default_primary, _summary
sys.path.insert(0, str(HERE))
from ablation import ARMS, primary_policy

STAGES = {"lex_scip": ("A", "B3"), **{name: ("A", "B1", "B2", "B3") for name in ARMS}}


class Reached(Exception):
    """Propagate an already-verified, checkpointed target hit out of native solves."""


class TargetObserver(lex.Observer):
    def __init__(self, x, archive, track_dual, monitor):
        super().__init__(x, archive, track_dual)
        self.monitor = monitor
        self.auditing = False

    def inspect(self):
        self.inspect_target()
        super().inspect()

    def inspect_target(self):
        x, m, monitor = self.x, self.x.model, self.monitor
        if monitor.hit is not None:
            raise Reached
        # PySCIPOpt exposes retained solutions, not a solution getter on an Event.
        # Inspect them on SOLFOUND, at node polls and on native return BEFORE the
        # solver's f_A/f_B incumbent and tie filters, in order of discovery.
        for sol in sorted(m.getSols(), key=m.getSolTime):
            self.check_candidate(sol, "scip_primal_pool_")

    def check_candidate(self, sol, source):
        if self.monitor.hit is not None:
            raise Reached
        x, m, monitor = self.x, self.x.model, self.monitor
        if time.monotonic() >= monitor.deadline:
            return
        def val(v):
            return v if isinstance(v, (float, int)) else m.getSolVal(sol, v)
        active = False
        for _, job in self.products:
            if val(job["active"]) > .5:
                active = True
                if not monitor.possible(val(job["last"]["e"])):
                    return
        if not active:
            return
        try:
            schedule = x.result(solution=sol)
            measured = monitor.physical(schedule)
        except (ValueError, KeyError, IndexError, StopIteration, AssertionError) as exc:
            monitor.last_rejection = str(exc)
            return
        schedule["cmax"] = measured["cmax"]

        def original_rows():
            if not m.checkSol(sol, original=True, completely=True, printreason=False):
                raise ValueError("Candidate contradicts the original equipment model")
            extra = {x.cmax.name: measured["cmax"]}
            if self.archive.key == "secondary":
                extra.update(lex.process_auxiliaries(x, schedule, measured))
            polished = m.createOrigSol()
            try:
                for v in m.getVars(transformed=False):
                    val = extra[v.name] if v.name in extra else m.getSolVal(sol, v)
                    if val:
                        m.setSolVal(polished, v, val)
                if not m.checkSol(polished, original=True, completely=True, printreason=False):
                    raise ValueError("Physical target candidate failed the full original-row check")
            finally:
                m.freeSol(polished)
            policy = monitor.native_policy
            calls = policy["agent"].get_telemetry()["callback_calls"] if policy.get("agent") else 0
            return dict(valid=True, checked_original_rows=m.getNConss(transformed=False),
                        candidate_pairs=x.P, cycles_per_chamber=x.Q,
                        learned_cut_calls=calls, installed_learned_policy=policy.get("policy"),
                        source="SCIP original rows after substituting physical return time/score")

        self.auditing = True
        try:
            if monitor.consider(schedule, source + self.archive.stage, original_rows, physical=measured):
                raise Reached
        finally:
            self.auditing = False


class CandidateChecks(lex.scip.Conshdlr):
    """Pass through every offered feasibility candidate, including candidates outside the pool."""
    feasible = {"result": lex.scip.SCIP_RESULT.FEASIBLE}

    def __init__(self, observer):
        self.observer = observer
        self.in_check = False

    def conscheck(self, constraints, solution, checkintegrality, checklprows, printreason, completely):
        o = self.observer
        # checkSol(original=True) itself executes this passive handler. It must
        # not recursively audit its own feasibility test.
        if self.in_check or o.auditing or o.error is not None or o.monitor.hit or solution is None:
            return self.feasible
        self.in_check = True
        try:
            o.check_candidate(solution, "scip_feasibility_check_")
        except Exception as exc:
            o.error = exc
            if 3 <= self.model.getStage() <= 9:
                self.model.interruptSolve()
        finally:
            self.in_check = False
        return self.feasible

    def consenfolp(self, constraints, nusefulconss, solinfeasible):
        return self.feasible

    def consenforelax(self, solution, constraints, nusefulconss, solinfeasible):
        return self.feasible

    def consenfops(self, constraints, nusefulconss, solinfeasible, objinfeasible):
        return self.feasible

    def conslock(self, constraint, locktype, nlockspos, nlocksneg):
        return {}


def register(x, observer):
    m = x.model
    m.includeEventhdlr(observer, "paired_fa_event", "check paired physical makespan before selection")
    m.includeConshdlr(CandidateChecks(observer), "paired_fa_check", "passive original candidate observation",
                      chckpriority=-10000000, enfopriority=-10000000, needscons=False,
                      sepafreq=-1, propfreq=-1, maxprerounds=0)



def optimize_until(x, observer, deadline):
    """SCIP's limit is cumulative on one model; the experiment's cutoff is absolute."""
    m = x.model
    while True:
        left = deadline - time.monotonic()
        if observer.error is not None:
            raise observer.error
        if observer.monitor.hit is not None:
            raise Reached
        if left <= 0.:
            return
        m.setRealParam("limits/time", max(0., m.getSolvingTime()) + left)
        m.optimize()
        if observer.error is not None:
            raise observer.error
        if str(m.getStatus()) == "userinterrupt" and not observer.met_bound:
            raise KeyboardInterrupt
        observer.inspect()
        if str(m.getStatus()) != "timelimit":
            return
        # Time checks in presolve and the LP solver can return early. A
        # timelimit preserves the tree, so give the unused wall time back to it.


@contextmanager
def instrument(monitor):
    # This module runs in one native worker per process; all historical modules
    # on disk and all other workers are unaffected by the scoped observer factory.
    def install(x, archive, track_dual=False):
        observer = TargetObserver(x, archive, track_dual, monitor)
        register(x, observer)
        return observer
    with patch.object(lex, "_install_observer", install), patch.object(lex, "_optimize", optimize_until):
        yield


def run_stages(method, schedule, assignment, spec, deadline, checkpoint, monitor):
    reference = spec["reference"]
    nominal_total = float(reference["registered_total_budget_seconds"])
    latest_a = float(reference["registered_latest_handoff_seconds"])
    phases = STAGES[method]
    old = spec.get("resume_record") or {}
    state = dict(old.get("target_lex_state") or {})
    if not state:
        state = dict(active="A", phase_start=0., finished={}, lb_A=spec["lb_A"], lb_B=spec["lb_B"],
                     initial=lex.verify_events(schedule)[1], primary_cap=None)
    else:
        state["finished"] = dict(state["finished"])
    best = [schedule, assignment]
    final = old

    def capture(record, doc, values):
        nonlocal final
        key = "lb_A" if record["stage"] == "A" else "lb_B"
        state[key] = max(state[key], record["global_lower"])
        final = dict(record, method=method, initial_metrics=state["initial"],
                     certified_global=(abs(doc["cmax"] - state["lb_A"]) <= lex.EPS and
                                       abs(record["metrics"]["secondary"] - state["lb_B"]) <= lex.EPS),
                     phase_certified_global=record["certified_global"],
                     global_lower_A=state["lb_A"], global_lower_B=state["lb_B"],
                     target_lex_state=dict(state, finished=dict(state["finished"])))
        best[:] = [doc, values]
        if checkpoint:
            checkpoint(final, doc, values)

    for stage in phases:
        if stage in state["finished"] or state["active"] is None:
            continue
        if stage != state["active"]:
            raise ValueError("Noncontiguous native ablation checkpoint")
        start = state["phase_start"]
        end = latest_a if stage == "A" else nominal_total
        if stage in ("B1", "B2"):
            end = min(nominal_total, start + (.1 if stage == "B1" else .6)*state["B_budget"])
        left = max(0., end - monitor.elapsed())
        cutoff = min(deadline, time.monotonic() + left)
        # Budget physical replay/serialization at an interior phase transition.
        reserve = min(12., max(0., cutoff - time.monotonic()) * .05) if cutoff < deadline - .01 else 0.
        soft_end = cutoff - reserve
        local = dict(spec, lb_A=state["lb_A"], lb_B=state["lb_B"])
        if stage == "A":
            local["spbs_seconds"] = 0. if method == "no_spbs" or old else 60.
        else:
            local["primary_cap"] = state["primary_cap"]
        last = []

        def within_stage(r, s, a):
            if time.monotonic() <= cutoff and monitor.hit is None:
                last[:] = [r, s, a]
                capture(r, s, a)

        if method == "lex_scip" and stage == "A":
            result = _default_primary(*best, local, soft_end, within_stage)
        else:
            result = lex.solve_stage(stage, *best, local, soft_end, within_stage)
        if time.monotonic() > cutoff:
            if last:
                r, s, a = last
                result = dict(r, stop_reason="wall_limit"), s, a
            else:
                result = lex.Archive(stage, *best, local, None).publish("wall_limit")
        r, s, a = result
        state["finished"][stage] = _summary(r, max(0., monitor.elapsed()-start))
        if stage == "A":
            state["primary_cap"] = r["metrics"]["cmax"]
            state["B_budget"] = max(0., nominal_total-monitor.elapsed())
        ended = (stage != "A" and r["certified_global"]) or stage == phases[-1]
        state["active"] = None if ended else phases[phases.index(stage)+1]
        state["phase_start"] = monitor.elapsed()
        capture(r, s, a)
        if ended or time.monotonic() >= deadline:
            break
    return final, *best


def sample_optimal_face(method, record, schedule, assignment, spec, monitor, checkpoint):
    """Enumerate distinct native binary patterns at the same optimal process score.

    The native objective is constant over this feasibility search. We never
    sort equal-process-score solutions by their makespan. A single continuous
    representative per binary pattern is sufficient for enumeration, so an
    exhausted pattern search is not a global infeasibility certificate.
    """
    target_b = record["metrics"]["secondary"]
    if method == "fb_only":
        cap = None
    else:
        cap = record["target_lex_state"]["primary_cap"]
    archive = lex.Archive("B3", schedule, assignment, dict(spec, primary_cap=cap or schedule["cmax"]), None)
    # No makespan-based restriction for process-only. The same protected
    # sublevel as the native B3 domain applies to a sequential lexicographic run.
    cfg = archive.cfg
    if cap is not None:
        from dataclasses import replace
        size = lex.capacity(cfg, cap + lex.CAP_TOL)
        cfg = replace(cfg, max_pairs=size["pairs"], max_cycles=size["cycles"])
    x = lex._model(cfg, spec)
    m = x.model
    progress = dict(record.get("face_enumeration") or {})
    progress.update(used=True, score_upper=target_b+lex.EPS, protected_cmax=cap,
                    rule="one feasible representative per binary pattern; no makespan ranking")
    progress.setdefault("checked_patterns", 0)
    # On a resumed run keep the same certified incumbent and continue with a
    # deterministic permutation. Full binary vectors and the SCIP tree are not checkpoints.
    attempt = progress.get("attempt", 0) + 1
    progress["attempt"] = attempt
    record = dict(record, face_enumeration=progress)
    def save(reason):
        out = dict(record, stop_reason=reason, face_enumeration=dict(progress))
        if checkpoint:
            checkpoint(out, schedule, assignment)
        return out, schedule, assignment
    try:
        if cap is not None:
            m.addCons(x.cmax <= cap + lex.CAP_TOL)
        score = x.minimize_process_score()
        m.addCons(score <= target_b + lex.EPS, name="same_optimal_process_score")
        m.setObjective(0., "minimize")
        m.setIntParam("randomization/permutationseed", int(spec["seed"]) + attempt - 1)
        m.setIntParam("limits/solutions", 1)
        class FaceObserver(TargetObserver):
            def inspect(self):
                self.inspect_target()

            def eventexec(self, event):
                if self.error:
                    return
                try:
                    self.inspect_target()
                except Exception as exc:
                    self.error = exc
                    self.model.interruptSolve()
        observer = FaceObserver(x, archive, False, monitor)
        register(x, observer)
        bits = [v for v in m.getVars(transformed=False) if v.vtype() == "BINARY"]
        save("enumerating_optimal_process_score")
        while time.monotonic() < monitor.deadline:
            optimize_until(x, observer, monitor.deadline)
            if time.monotonic() >= monitor.deadline:
                return save("wall_limit")
            sol = m.getBestSol()
            if sol is None:
                status = str(m.getStatus())
                progress["native_status"] = status
                return save("discrete_process_face_exhausted" if status == "infeasible" else status)
            if not m.checkSol(sol, original=True, completely=True, printreason=False):
                raise ValueError("Native process-face witness violates original rows")
            selected = [m.getSolVal(sol,v) > .5 for v in bits]
            progress["checked_patterns"] += 1
            m.freeTransform()
            m.addCons(lex.scip.quicksum((1 - v) if one else v for v, one in zip(bits, selected)) >= 1)
            save("enumerating_optimal_process_score")
        return save("wall_limit")
    finally:
        m.freeProb()


def run_native(method, schedule, assignment, spec, deadline, checkpoint, monitor):
    if method not in ("fa_only", "fb_only", *STAGES):
        raise ValueError(method)
    monitor.native_policy = {}
    with instrument(monitor), primary_policy(method, monitor.native_policy):
        try:
            if method in ("fa_only", "fb_only"):
                local = dict(spec)
                # A worker killed immediately after registering its initial schedule may
                # have a physical checkpoint but not a native SingleArchive checkpoint.
                if not (local.get("resume_record") or {}).get("global_lower"):
                    local.pop("resume_record", None)
                if (spec.get("resume_record") or {}).get("face_enumeration"):
                    result = spec["resume_record"], schedule, assignment
                else:
                    result = single.run(method, schedule, assignment, local, deadline, checkpoint)
            else:
                result = run_stages(method, schedule, assignment, spec, deadline, checkpoint, monitor)
            r, s, a = result
            face = (method == "fb_only" and r["certified_global"]) or (
                method in STAGES and r["stage"] != "A" and r.get("phase_certified_global"))
            if face and time.monotonic() < deadline and monitor.hit is None:
                return sample_optimal_face(method, r, s, a, spec, monitor, checkpoint)
            return result
        except Reached:
            return monitor.hit_result()
