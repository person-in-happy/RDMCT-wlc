"""Single-threaded fixed-budget paired component ablation. Run campaign.py for batch/resume."""
import argparse
import json
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import time

for variable in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS"):
    os.environ[variable]="1"
os.environ["CUDA_VISIBLE_DEVICES"]=""

from trial import ARMS, BASE, CASES, HERE, JMS, TOL, Trial, audit_schedule, digest, metrics, native, read, rel, save
import psutil


def ticker(folder, pid, born):
    while psutil.pid_exists(pid):
        try:
            proc=psutil.Process(pid)
            if abs(proc.create_time()-born)>.05:
                return
            if (folder/"clock.json").exists():
                clock=read(folder/"clock.json")
                elapsed=clock["used_s"]+(max(0.,time.time()-clock["stamp"]) if clock["active"] else 0)
                save(folder/"pulse.json",dict(session=clock["session"],used_s=min(clock["wall_budget"],elapsed)))
        except (psutil.NoSuchProcess,FileNotFoundError):
            return
        time.sleep(.5)


def secondary(ctx):
    from large_endpoints import fixed_secondary
    from score import physical_lower
    started=ctx.elapsed()
    snap=ctx.out/"handoff.json"
    if snap.exists():
        hand=read(snap)
    else:
        hand=dict(path=rel(ctx.best_path),sha256=digest(ctx.best_path),f_A=ctx.best_values[0],f_B=ctx.best_values[1],
                  charged_s=min(started,ctx.stage_a_s),start_B_s=started,global_A_floor=ctx.lower)
        save(snap,hand)
    cutoff=min(ctx.total_s,hand["start_B_s"]+ctx.stage_b_s)
    floor=physical_lower(ctx.cfg)
    receipts=[]
    for domain,share in (("fixed",.2),("orders",.55),("full",1.)):
        if ctx.case=="E6" and domain!="fixed":
            continue
        path=ctx.out/("secondary_"+domain+".json")
        if path.exists():
            receipts.append(read(path));continue
        data=read(ctx.best_path)
        cap=hand["f_A"]
        if ctx.best_values[1] <= floor+TOL:
            break
        deadline=cutoff if ctx.case=="E6" else min(cutoff,hand["start_B_s"]+ctx.stage_b_s*share)
        remaining=ctx.budget_until(deadline)
        if remaining<1.:
            continue
        if domain=="fixed":
            result,details=fixed_secondary(data,0.,max(.1,remaining-1.5))
            if metrics(result)["cmax"]<=cap+TOL and ctx.elapsed()<=deadline:
                ctx.observe(result,"B:fixed")
            details={k:v for k,v in details.items() if k not in ("fixed_lock_slot_assignment","physical_replay")}
        else:
            details=structural_secondary(ctx,data,cap,domain,deadline)
        rec=dict(domain=domain,deadline_s=deadline,end_s=ctx.elapsed(),details=details)
        save(path,rec);receipts.append(rec)
    return dict(stages=receipts,global_f_B_lower=floor,
                scope="Timing and synchronization within fixed handoff" if ctx.case=="E6" else "Fixed, orders and full candidate domains")


def structural_secondary(ctx,data,cap,domain,deadline):
    from dataclasses import replace
    from bounds import capacity
    from native_primary import native_values,checked_output
    plan=capacity(ctx.cfg,cap+3e-5)
    cfg=replace(ctx.cfg,max_pairs=plan["pairs"],max_cycles=plan["cycles"])
    initial=native_values(data,ctx.cfg)
    folder=ctx.out/("B_"+domain)
    folder.mkdir(exist_ok=True)
    x=native.model.Integrated(cfg)
    m=x.model
    try:
        native.quadratic.cell.scip_settings(m,dict(n=int(ctx.reference["n"]),seed=ctx.seed,seconds=max(.1,ctx.budget_until(deadline)),gap=0.),folder)
        m.setRealParam("numerics/feastol",1e-5)
        m.setRealParam("limits/memory",4600. if ctx.case=="D6" else 1800.)
        base=m.getVars(transformed=False)
        m.addCons(x.cmax<=cap+1e-7)
        if domain=="orders":
            for v in base:
                if v.name.startswith(("jp_","pj_","jc_used_","jc_kind_","jc_occ_","front_")) and v.vtype()!="CONTINUOUS":
                    bit=round(initial.get(v.name,0))
                    m.chgVarLb(v,bit);m.chgVarUb(v,bit)
        obj,aux=native.quadratic.objective_terms(x,initial,fixed=False)
        m.setObjective(obj,"minimize")
        warm=native.quadratic.cell.attach(x,initial|aux)
        if not m.addSol(warm):
            raise ValueError("Stage B seed schedule rejected")
        def capture(sol):
            when=ctx.elapsed()
            if sol is not None and when<=deadline and m.getSolObjVal(sol)<ctx.best_values[1]-TOL:
                try:
                    doc=checked_output(x,sol,ctx.cfg)
                    if metrics(doc)["cmax"]<=cap+TOL:
                        ctx.observe(doc,"B:"+domain,when)
                except (AssertionError,ValueError) as exc:
                    with (folder/"rejected.log").open("a",encoding="utf-8") as f:
                        f.write(str(exc)+"\n")
        class Observer(native.scip.Eventhdlr):
            def eventinit(self): self.model.catchEvent(native.scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
            def eventexit(self): self.model.dropEvent(native.scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
            def eventexec(self,event): capture(self.model.getBestSol())
        m.includeEventhdlr(Observer(),"verified_secondary","Physical endpoints at discovery")
        remaining=ctx.budget_until(deadline)
        if remaining<.5:
            return dict(status="setup_reached_stage_deadline")
        m.setRealParam("limits/time",max(.1,remaining-.4))
        m.optimize()
        capture(m.getBestSol())
        return dict(status=str(m.getStatus()),seconds=m.getSolvingTime(),bound=m.getDualbound(),
                    nodes=m.getNTotalNodes(),upper=m.getPrimalbound(),global_scope=domain=="full")
    finally:
        m.freeProb()


def execute(ctx):
    if ctx.case=="E6":
        from large_primary import run_e6
    else:
        from native_primary import run as run_native
    ctx.start()
    owner=psutil.Process()
    clock=subprocess.Popen([sys.executable,"-B",str(__file__),"--ticker",str(ctx.out),str(owner.pid),str(owner.create_time())],
                             stdout=subprocess.DEVNULL)
    try:
        first=ctx.out/"primary.json"
        if not first.exists():
            record=run_e6(ctx) if ctx.case=="E6" else run_native(ctx)
            save(first,record if record is not None else dict(scope="Moving resource-order windows"))
        if ctx.best_path is None:
            raise RuntimeError("The common constructive schedule is missing")
        record=secondary(ctx)
        ctx.pause()
        doc=read(ctx.best_path)
        audit=audit_schedule(doc,ctx.cfg)
        elapsed=ctx.elapsed()
        def hit(both):
            return next((r["at_s"] for r in ctx.trace if r["f_A"]<=ctx.target[0]+TOL and (not both or r["f_B"]<=ctx.target[1]+TOL)),None)
        save(ctx.out/"result.json",dict(case=ctx.case,seed=ctx.seed,arm=ctx.arm,budget_s=ctx.total_s,
             stage_a_budget_s=ctx.stage_a_s,stage_b_budget_s=ctx.stage_b_s,charged_s=min(ctx.total_s,elapsed),
             returned_s=elapsed, f_A=audit["f_A"],f_B=audit["f_B"],target_f_A=ctx.target[0],target_f_B=ctx.target[1],
             target_A_hit_s=hit(False),target_pair_hit_s=hit(True),global_pdi_A_pct_s=ctx.initial_pdi(),global_A_lower=ctx.lower,
             schedule_path=rel(ctx.best_path),schedule_sha256=digest(ctx.best_path),replay=audit,secondary=record,
             trace_sha256=digest(ctx.trace_file),global_pdi_scope="Verified incumbent trajectory vs one published global lower bound, on the charged preparation+primary clock"))
    finally:
        ctx.pause()
        clock.terminate();clock.wait()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base",type=Path,default=BASE)
    parser.add_argument("--case",choices=CASES)
    parser.add_argument("--seed",type=int,choices=(1,2,3))
    parser.add_argument("--arm",choices=ARMS)
    parser.add_argument("--stage-a",type=float,default=3000.)
    parser.add_argument("--stage-b",type=float,default=600.)
    parser.add_argument("--ticker",nargs=3)
    a=parser.parse_args()
    if a.ticker:
        ticker(Path(a.ticker[0]),int(a.ticker[1]),float(a.ticker[2]))
    else:
        if a.base.resolve()==BASE.resolve() and (a.stage_a,a.stage_b)!=(3000.,600.):
            parser.error("Use an isolated --base for a pilot")
        folder=a.base.resolve()/"cells"/f"{a.case}__s{a.seed}__{a.arm}"
        folder.mkdir(parents=True,exist_ok=True)
        with (folder/"worker.lock").open("a+b") as lock:
            lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            if not (folder/"result.json").exists():
                execute(Trial(a.base.resolve(),a.case,a.seed,a.arm,a.stage_a,a.stage_b))
