"""Finish only the missing first 1% Stage B clock on the original B6/3 HEM handoff."""
import argparse
import math
from pathlib import Path
import threading
import time
import sys

import stages
from trial import digest, read, save
from run import controller_lock


HERE = Path(__file__).resolve().parent
PAPER = HERE.parents[1]
DEFAULT = PAPER/"results"/HERE.name/"B6_from_3c"/"hem_s3_secondary"


def run(folder):
    cfg, _ = stages.case_config("B6")
    parent = PAPER/"results/residence_objective_20261125/runs/t5_3_hem"
    archive = PAPER/"results/table5_matched_target_20261124/runs/s3_hem"
    ref = PAPER/"results/huber_residence_20261125/runs/ref5_3/timing.json"
    state = read(parent/"progress.json")
    witness = state["handoff"]
    prefix = read(parent/"A_reuse.json")
    source = Path(witness["path"])
    cutoff = read(ref)["total_s"]
    handoff_s = witness["at"]
    budget = cutoff - handoff_s
    if not (digest(source) == witness["digest"] == prefix["handoff_file"] and
            digest(archive/"progress.json") == prefix["source_progress_sha256"] and
            digest(archive/"A_attempt1/solver.log") == prefix["A_log_sha256"] and
            prefix["all_preceding_native_solutions_had_larger_makespan"] and
            prefix["restored_seconds"] == handoff_s and 0 < budget < cutoff):
        raise ValueError("Invalid historical HEM handoff or seed-specific reference")
    endpoint = folder/"result.json"
    if endpoint.exists():
        done = read(endpoint)
        if done["handoff_sha256"] != digest(source) or done["schedule_sha256"] != digest(folder/"schedule.json.gz"):
            raise ValueError("Existing endpoint differs from its source")
        print("complete 1/1; verified existing endpoint; remaining 0s", flush=True)
        return
    status_file = folder/"status.json"
    prior = read(status_file)["secondary_elapsed_s"] if status_file.exists() else 0.
    stop = threading.Event()
    start = time.perf_counter()
    elapsed = lambda: prior + time.perf_counter() - start
    def progress():
        while not stop.is_set():
            used = min(budget, elapsed())
            save(status_file, dict(state="running", completed=0, failed=0, secondary_elapsed_s=used,
                                   estimated_remaining_s=max(0,budget-used), estimated_total_s=budget,
                                   estimate_basis="remaining allowed clock after historical Stage A"))
            print(f"0/1 | failed 0 | elapsed {used:.2f}s | ceiling {budget:.2f}s | remaining <= {budget-used:.2f}s", flush=True)
            stop.wait(.25)
    beat = threading.Thread(target=progress, daemon=True)
    beat.start()
    x = None
    try:
        native = stages.native
        cell = native.quadratic.cell
        checked = cell.lift(cfg, cell.values(source), witness["cycles"], rebuild=True)
        if not checked or not checked[3]["valid"]:
            raise ValueError("Original 71940-row handoff failed replay")
        handoff, vals = checked[0], checked[1]["nonzero"]
        saved = handoff
        audit = stages.audit_schedule(handoff, cfg)
        if abs(audit["f_A"]-witness["a"])>1e-4 or abs(audit["f_B"]-witness["b"])>1e-4:
            raise ValueError("Replayed objectives differ from the frozen handoff")
        x = native.model.Integrated(cfg)
        m = x.model
        cell.scip_settings(m, dict(n=4, seed=3, seconds=None, gap=.01), folder)
        m.setRealParam("numerics/feastol", 1e-8)
        for variable in m.getVars(transformed=False):
            if variable.vtype() != "CONTINUOUS" and not variable.name.startswith("sync_"):
                bit = round(vals.get(variable.name,0.))
                m.chgVarLb(variable,bit)
                m.chgVarUb(variable,bit)
        m.addCons(x.cmax <= audit["f_A"]+1e-6)
        objective, extra = native.quadratic.objective_terms(x, vals, True)
        m.setObjective(objective, "minimize")
        if not m.addSol(cell.attach(x, vals|extra)):
            raise ValueError("Verified warm solution was rejected")
        dual = 0.
        class Monitor(native.scip.Eventhdlr):
            flags = (native.scip.SCIP_EVENTTYPE.BESTSOLFOUND | native.scip.SCIP_EVENTTYPE.DUALBOUNDIMPROVED |
                     native.scip.SCIP_EVENTTYPE.LPSOLVED | native.scip.SCIP_EVENTTYPE.NODESOLVED)
            def eventinit(self): self.model.catchEvent(self.flags,self)
            def eventexit(self): self.model.dropEvent(self.flags,self)
            def eventexec(self,event):
                nonlocal dual, saved, audit
                if elapsed() >= budget:
                    self.model.interruptSolve()
                    return
                lb = self.model.getDualbound()
                if math.isfinite(lb) and 0 <= lb <= audit["f_B"]+1e-4:
                    dual = max(dual,lb)
                sol = self.model.getBestSol()
                if sol is not None and self.model.getSolObjVal(sol) < audit["f_B"] - 1e-6:
                    candidate = x.result(solution=sol)
                    check = stages.audit_schedule(candidate,cfg)
                    stages.audit_structure(handoff, candidate)
                    if check["f_B"] < audit["f_B"]:
                        saved, audit = candidate, check
        m.includeEventhdlr(Monitor(), "cutoff_evidence","Record in-budget retiming and bound")
        left = budget-elapsed()
        native_status = "unstarted"
        if left > .001:
            m.setRealParam("limits/time", max(.001,left))
            m.optimizeNogil()
            used = elapsed()
            native_status = str(m.getStatus())
            if used <= budget and native_status in ("optimal","gaplimit"):
                best = m.getBestSol()
                if best is None:
                    raise ValueError("A first-stop certificate requires a feasible native incumbent")
                candidate = x.result(solution=best)
                checked_end = stages.audit_schedule(candidate,cfg)
                stages.audit_structure(handoff,candidate)
                if checked_end["f_B"] < audit["f_B"]-1e-6:
                    saved, audit = candidate, checked_end
                dual = m.getDualbound()
            elif used < budget and native_status not in ("timelimit","userinterrupt"):
                raise RuntimeError(f"Unexpected early return {native_status}")
        else:
            used = elapsed()
        charged = min(used,budget)
        in_time = used <= budget and native_status in ("optimal","gaplimit")
        gap = (audit["f_B"]-dual)/dual if dual>0 else None
        if in_time and (gap is None or gap > .01+1e-7 or gap < -1e-5):
            raise ValueError("Invalid first-stop secondary gap")
        stop.set()
        beat.join()
        save(folder/"schedule.json.gz", saved)
        source_files = [source,parent/"progress.json",parent/"A_reuse.json",archive/"A_attempt1/solver.log",ref]
        result = dict(valid=True, case="B6",seed=3,method="hem", primary_prefix_s=handoff_s,
                      cap_s=cutoff, remaining_cap_s=budget, charged_s=charged+handoff_s, secondary_s=charged,
                      native_status=native_status,status="first_1pct" if in_time else "time_limit",
                      lower=dual,gap=gap, upper=audit["f_B"], replay=audit, historical_prefix_rounds=prefix["restored_calls"],
                      handoff_sha256=digest(source), handoff_path=str(source), handoff_cycles=witness["cycles"],
                      schedule_sha256=digest(folder/"schedule.json.gz"), source_sha256={str(p):digest(p) for p in source_files},
                      supplement_sha256=digest(Path(__file__)), native_log_sha256=digest(folder/"solver.log"),
                      gap_limit=.01, scope="fixed native original structure; synchronization bits and clocks free")
        save(endpoint,result)
        save(status_file, dict(state="complete",completed=1,failed=0,secondary_elapsed_s=charged,
                               estimated_remaining_s=0., estimated_total_s=charged))
        print(f"complete 1/1 | failed 0 | charged B {charged:.6f}s | paired total {result['charged_s']:.6f}s | gap {gap}", flush=True)
    finally:
        stop.set()
        beat.join()
        if x is not None:
            x.model.freeProb()

if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT)
    folder=parser.parse_args().output.resolve()
    folder.mkdir(parents=True,exist_ok=True)
    with controller_lock(folder/"worker.lock"):
        run(folder)
