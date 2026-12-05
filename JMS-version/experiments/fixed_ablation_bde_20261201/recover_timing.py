"""Resume a failed fixed-handoff worker with a strictly feasible warm assignment."""
import argparse
import math
import msvcrt
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from trial import JMS, Trial, audit_schedule, digest, metrics, native, read, save
import large_endpoints as projection
from audit_large import audit_structure
sys.path.insert(0, str(Path(__file__).resolve().parent))
from worker import execute

ERROR = "Active-event model rejected verified handoff clocks"
REPAIR_RADIUS = 2e-6
FEASTOL = 1e-8


def checked_warm(p):
    m = p.model
    sol = m.createSol()
    try:
        for v in m.getVars(transformed=False):
            m.setSolVal(sol, v, p.warm[v.name])
        return bool(m.checkSol(sol, original=True, completely=True, printreason=False))
    finally:
        m.freeSol(sol)


def numerical_rows(p):
    return [dict(before=a, after=b, lag=lag, residual=p.warm[a]+lag-p.warm[b])
            for (a,b),lag in p.rows.items() if p.warm[a]+lag > p.warm[b]+FEASTOL]


def near_integral(p):
    return {key: round(p.warm[key]) if abs(p.warm[key]-round(p.warm[key])) <= REPAIR_RADIUS else p.warm[key]
            for key in p.t}


def feasible_clocks(initial, seconds):
    # The auxiliary model is used only to generate an initial assignment. Keep
    # exactly the inherited synchronization choices and all inherited clock rows.
    p = projection._ActiveRetiming(initial)
    m = p.model
    try:
        d = m.addVar("max_warm_clock_change", lb=0., ub=REPAIR_RADIUS)
        for name,v in p.t.items():
            m.addCons(v <= p.warm[name]+d)
            m.addCons(v >= p.warm[name]-d)
        for v in m.getVars(transformed=False):
            if v.vtype() == "BINARY":
                m.chgVarLb(v,round(p.warm[v.name]))
                m.chgVarUb(v,round(p.warm[v.name]))
        m.setObjective(d,"minimize")
        m.setRealParam("limits/time",max(.01,min(5.,seconds)))
        m.optimize()
        sol=m.getBestSol()
        if sol is None:
            raise ValueError("No same-structure feasible warm clocks within numerical radius")
        return {name:m.getSolVal(sol,v) for name,v in p.t.items()}
    finally:
        m.freeProb()


def repair_warm(p, initial, clocks):
    if max(abs(clocks[key]-p.warm[key]) for key in p.t) > REPAIR_RADIUS+FEASTOL:
        raise ValueError("Clock recovery exceeded its numerical radius")
    updated = projection._clocked_schedule(initial,clocks)
    structure = audit_structure(initial,updated)
    audit = audit_schedule(updated,p.cfg)
    if audit["f_A"] > metrics(initial)["cmax"]+1e-6+FEASTOL:
        raise ValueError("Recovered clock assignment exceeds the original registered cap")
    fixed = projection._ActiveRetiming(updated)
    try:
        # Keep the original matrix, variable bounds, objective and clock cap.
        # Only warm values change; the original order of every sync binary stays.
        proposed = {name:(p.warm[name] if name.startswith("sync_") else fixed.warm[name]) for name in p.warm}
    finally:
        fixed.model.freeProb()
    old = p.warm
    p.warm = proposed
    if not checked_warm(p):
        p.warm = old
        raise ValueError("Numerical warm assignment failed the unchanged projection")
    original, _ = native.check(updated,p.cfg)
    return updated, dict(structure=structure, physical=audit, original_rows=original,
                         maximum_clock_correction=max(abs(clocks[k]-old[k]) for k in p.t),
                         original_projection_check=True)


def fixed_solver(ctx,schedule,relative_gap,seconds):
    began = time.monotonic()
    p = projection._ActiveRetiming(schedule)
    try:
        receipt = dict(registered_cap=p.initial_score["cmax"]+1e-6,original_cutoff_s=seconds,feastol=p.model.getParam("numerics/feastol"),
                       handoff_sha256=read(ctx.out/"handoff.json")["sha256"],original_rows_violated=numerical_rows(p),
                       original_warm_valid=checked_warm(p),attempts=[])
        if receipt["feastol"] != FEASTOL:
            raise ValueError("Unexpected inherited projection tolerance")
        if not receipt["original_warm_valid"]:
            for name in ("snap_near_integer","nearest_feasible_clock"):
                try:
                    clocks = near_integral(p) if name=="snap_near_integer" else feasible_clocks(schedule,seconds-(time.monotonic()-began))
                    corrected, proof = repair_warm(p,schedule,clocks)
                    save(ctx.out/"recovered_warm.json.gz",corrected)
                    receipt.update(repair=name,proof=proof,warm_sha256=digest(ctx.out/"recovered_warm.json.gz"))
                    break
                except (KeyError, ValueError, AssertionError) as exc:
                    receipt["attempts"].append(dict(method=name,error=str(exc)))
            else:
                save(ctx.out/"fixed_timing_recovery.json",receipt)
                raise ValueError("No valid repair of the archived handoff assignment")
        save(ctx.out/"fixed_timing_recovery.json",receipt)
        remaining = seconds - (time.monotonic()-began)
        if remaining <= .02:
            return schedule, dict(status="repair_reached_initial_stage_deadline", scope="unchanged fixed-structure model",
                                  wall_seconds=time.monotonic()-began)
        data, details=p.solve(relative_gap, remaining)
        details.update(wall_seconds=time.monotonic()-began,cap=p.initial_score["cmax"]+1e-6,
                       score=metrics(data),full_native_row_replay=False,warm_recovery="fixed_timing_recovery.json")
        return data,details
    finally:
        p.model.freeProb()


def restart(base,case,seed,arm):
    folder=base/"cells"/f"{case}__s{seed}__{arm}"
    if (folder/"result.json").exists():
        return
    trigger=[p for p in folder.glob("worker_attempt*.log") if ERROR in p.read_text(encoding="utf8",errors="ignore")]
    if not trigger or not (folder/"primary.json").exists() or not (folder/"handoff.json").exists():
        raise ValueError("A failed verified primary-to-secondary handoff is required for this recovery")
    with (folder/"worker.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        if (folder/"result.json").exists():
            return
        hand=read(folder/"handoff.json")
        if digest(JMS/hand["path"]) != hand["sha256"]:
            raise ValueError("Stage A handoff changed")
        ctx=Trial(base,case,seed,arm,3000.,600.)
        before=ctx.elapsed()
        cap=min(ctx.total_s,hand["start_B_s"]+ctx.stage_b_s)
        print(f"{case} s{seed} {arm}: verified primary handoff; charged {before:.2f}, remaining through B cutoff {max(0,cap-before):.2f}s",flush=True)
        with patch.object(projection,"fixed_secondary",lambda data,gap,allowance: fixed_solver(ctx,data,gap,allowance)):
            execute(ctx)
        save(folder/"recovery_completion.json",dict(prior_failure_logs={p.name:digest(p) for p in trigger},
             preserved_handoff=hand["sha256"],start_charged_s=before,B_deadline=cap,result_sha256=digest(folder/"result.json")))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base",type=Path,required=True)
    parser.add_argument("--case",required=True,choices=("B3","B6","D6"))
    parser.add_argument("--seed",type=int,required=True,choices=(1,2,3))
    parser.add_argument("--arm",required=True,choices=("full","hem","scip","no_spbs","no_rerank"))
    args=parser.parse_args()
    restart(args.base.resolve(),args.case,args.seed,args.arm)
