"""Native primary stage with passive telemetry inside the actual learned selector."""
import csv
from dataclasses import replace
import hashlib
import json
import math
import time

from native_primary import capacity, checked_output, native_values, policy, prepare_native, strengthen
from trial import TOL, digest, metrics, native, read, rel, save


class Decisions:
    """Observe the method's returned selection without installing another cut selector."""
    def __init__(self, agent, directory):
        self.calls = self.selected = self.candidates = 0
        self.fallback_calls = 0
        self.digest = hashlib.sha256()
        self.file = (directory / "cut_decisions.csv").open("w", newline="", encoding="utf8", buffering=1)
        self.csv = csv.writer(self.file)
        self.csv.writerow(("call", "root", "offered", "forced", "allowed", "selected", "selected_candidate_indices", "order_sha256"))
        self.agent = agent
        if agent is None:
            return
        fallback = agent._fallback_cutsel_result
        def tracked_fallback(*args, **kwargs):
            self.fallback_calls += 1
            return fallback(*args, **kwargs)
        agent._fallback_cutsel_result = tracked_fallback
        original = agent.cutselselect
        def measured(cuts, forcedcuts, root, maxnselectedcuts):
            # SCIP/PySCIPOpt supplies exactly the same Row instances that the
            # installed policy reorders. Hash the selected indices and names.
            positions = {id(row): i for i, row in enumerate(cuts)}
            answer = original(cuts, forcedcuts, root, maxnselectedcuts)
            count = int(answer["nselectedcuts"])
            selected = answer.get("cuts", cuts)[:count]
            indices = [positions[id(row)] for row in selected]
            sha = hashlib.sha256(json.dumps([(i, row.name) for i, row in zip(indices, selected)],
                                            separators=(",", ":")).encode()).hexdigest()
            self.calls += 1
            self.candidates += len(cuts)
            self.selected += count
            self.digest.update(sha.encode())
            self.csv.writerow((self.calls, int(root), len(cuts), len(forcedcuts), maxnselectedcuts, count,
                               " ".join(map(str, indices)), sha))
            return answer
        agent.cutselselect = measured

    def finish(self):
        self.file.close()
        telemetry = self.agent.get_telemetry() if self.agent is not None else None
        if telemetry is not None and telemetry["callback_calls"] != self.calls:
            raise RuntimeError(f"Direct selector callback counter disagreement {self.calls} vs {telemetry}")
        return dict(calls=self.calls if self.agent is not None else None, policy_telemetry=telemetry,
                    fallback_calls=self.fallback_calls if self.agent is not None else None,
                    optional_selected=self.selected, offered=self.candidates, ordered_decisions_sha256=self.digest.hexdigest())


def run(ctx):
    initial, values, raw = prepare_native(ctx)
    incumbent = read(ctx.best_path)
    if metrics(incumbent)["cmax"] < metrics(initial)["cmax"]-TOL:
        initial, values = incumbent, native_values(incumbent, ctx.cfg)
    cap = math.ceil(metrics(raw)["cmax"]-1e-7)
    dimensions = capacity(ctx.cfg, cap)
    domain = replace(ctx.cfg, max_pairs=dimensions["pairs"], max_cycles=dimensions["cycles"])
    info = dict(case=ctx.case, seed=ctx.seed, arm=ctx.arm, raw_cmax=metrics(raw)["cmax"],
                initial_cmax=metrics(initial)["cmax"], domain=dimensions, global_lower=ctx.lower,
                lower_source=ctx.reference["evidence"], candidate_scope="All improving schedules within common raw cap",
                observation="Direct actual policy dispatch; default measured from unmodified native cut-selector statistics")
    if ctx.budget_until(ctx.stage_a_s)<1 or ctx.best_values[0] <= ctx.lower+TOL:
        return dict(info, status="budget_or_global_bound", calls=0)
    folder = ctx.out/f"primary_{time.time_ns()}"
    folder.mkdir()
    x = native.model.Integrated(domain)
    m = x.model
    decisions = None
    try:
        native.quadratic.cell.scip_settings(m, dict(n=int(ctx.reference["n"]), seed=ctx.seed, seconds=ctx.stage_a_s, gap=0.), folder)
        m.setRealParam("limits/memory", 4600 if ctx.case=="D6" else 1800)
        m.setRealParam("numerics/feastol",1e-6)
        strengthen(x, dimensions, raw, cap)
        m.addCons(x.cmax >= ctx.lower-1e-7, name="published_global_lower")
        m.setObjective(x.cmax,"minimize")
        lp = folder/"native_original.lp"
        m.writeProblem(str(lp), verbose=False)
        info.update(native_lp=rel(lp), native_lp_sha256=digest(lp))
        warm = native.quadratic.cell.attach(x, values)
        if not m.addSol(warm):
            raise ValueError("Initial assignment rejected")
        agent, info["policy"] = policy(m,ctx.arm,ctx.seed)
        decisions = Decisions(agent,folder)
        scip=native.scip
        class Observer(scip.Eventhdlr):
            def eventinit(self):
                self.model.catchEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
            def eventexit(self):
                self.model.dropEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
            def eventexec(self,event):
                at=ctx.elapsed()
                sol=m.getBestSol()
                if sol is not None and at<=ctx.stage_a_s and m.getSolObjVal(sol)<ctx.best_values[0]-TOL:
                    try:
                        ctx.observe(checked_output(x,sol,ctx.cfg),"A:SCIP",at)
                    except (ValueError,AssertionError) as exc:
                        with (folder/"rejected.log").open("a",encoding="utf8") as f:
                            f.write(str(exc)+"\n")
        m.includeEventhdlr(Observer(),"verified_primary","Time-stamped globally feasible incumbents")
        left = ctx.budget_until(ctx.stage_a_s)
        if left < .05:
            return dict(info, status="model_setup_used_budget", **decisions.finish())
        m.setRealParam("limits/time", max(.02,left-.5))
        m.optimize()
        sol=m.getBestSol()
        if sol is not None and m.getSolObjVal(sol)<ctx.best_values[0]-TOL and ctx.elapsed()<=ctx.stage_a_s:
            ctx.observe(checked_output(x,sol,ctx.cfg),"A:SCIP:end")
        stats = folder/"native_statistics.json"
        m.writeStatisticsJson(str(stats))
        plugins = read(stats)["cutsel"]["plugins"]
        dispatch = decisions.finish()
        if agent is None:
            dispatch["calls"] = sum(entry["calls"] for entry in plugins.values())
            dispatch["optional_selected"] = sum(entry["selected"] for entry in plugins.values())
        return dict(info, **dispatch, status=str(m.getStatus()), charged_at_return_s=ctx.elapsed(),
                    native_statistics=rel(stats), native_statistics_sha256=digest(stats), cutsel_plugins=plugins,
                    cut_decisions=rel(folder/"cut_decisions.csv"), cut_decisions_sha256=digest(folder/"cut_decisions.csv"),
                    native_cuts_applied=m.getNCutsApplied(),
                    solver_seconds=m.getSolvingTime(), native_pdi=m.getPrimalDualIntegral(),
                    global_dual=m.getDualbound(), native_upper=m.getPrimalbound(),
                    nodes=m.getNTotalNodes(), iterations=m.getNLPIterations(),
                    model_rows=x.original_dimensions["constraints"], variables=x.original_dimensions["variables"])
    finally:
        if decisions is not None and not decisions.file.closed:
            decisions.file.close()
        m.freeProb()
