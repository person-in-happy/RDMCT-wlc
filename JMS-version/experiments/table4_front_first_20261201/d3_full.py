"""Release all D3 structural choices for a cumulative 300 s of single-threaded makespan-only SCIP search."""
import argparse
from dataclasses import replace
import msvcrt
from pathlib import Path
import subprocess
import sys
import time

import psutil

import run as r
from bounds import strengthen

OUT = r.JMS / "results/table4_D3_free_primary_20261201"
BASE = r.OUT / "D3" / "A"
LIMIT = 300.


def initial():
    rec = r.restore(BASE)
    r.checked(rec["metrics"]["cmax"]==1231. and rec["bound"]==1219.,"Changed D3 initialization")
    return rec


def protocol():
    rec=initial()
    evidence=r.JMS/rec["bound_evidence"][-1]
    gate=r.read(evidence)
    r.checked(r.sha(r.JMS/gate["lower_source"])==gate["lower_sha256"],"Changed global lower-bound certificate")
    return dict(case="D3", budget_s=LIMIT, threads=1, seed=1, lower=rec["bound"], initial=rec["schedule_sha256"],
                assignment=rec["assignment_sha256"], lower_certificate=r.rel(evidence), lower_certificate_sha256=r.sha(evidence),
                bound_origin=gate["lower_source"], bound_origin_sha256=gate["lower_sha256"],
                code=r.sha(Path(__file__)),fixed_structure_variables=0,objective="Cmax only",
                memory_mib=4600,scope="all makespan-improving feasible schedules with a proven cap-dependent pair/cycle count bound",
                recovery="Reuse same input, best validated witness and bound. Restart the native tree with remaining cumulative search time. The independent controller samples the clock at 1 s intervals.")


def checked_candidate(model, sol, native, seed, cfg):
    doc=model.result(solution=sol)
    doc["config"]=seed["config"]
    score=r.metrics(doc)
    vals={var.name:model.model.getSolVal(sol,var) for var in native}
    doc["cmax"]=vals[model.cmax.name]=score["cmax"]
    if model.Q<2*sum(sum(z.values())+z.get("2x2",0) for z in cfg.load_ports.values()):
        for c in cfg.chambers:
            vals[f"empty_boundary_{c}_{model.Q}"]=cfg.horizon
    replay=r.audit(doc,vals)
    return doc,vals,replay


def solve(out, limit, stop=None):
    starting=initial()
    incumbent=r.restore(out/"incumbent") if (out/"incumbent/result.json").exists() else starting
    raw=r.read(r.JMS/incumbent["schedule"])
    vals=r.v.quadratic.cell.values(r.JMS/incumbent["assignment"])
    cfg=r.v.Config(**raw["config"])
    upper=incumbent["metrics"]["cmax"]
    saved=out/"bound.json"
    # A transformed-stage event can temporarily expose a cutoff as a bound.
    # Only a completed native attempt may contribute an original-space dual bound.
    earlier=r.read(out/"history.json") if (out/"history.json").exists() else []
    lower=max([starting["bound"]]+[s["native_lower"] for s in earlier
                                  if -1e19<s["native_lower"]<=upper+r.EPS])
    clock=out/"clock.json"
    used=r.read(clock)["used"] if clock.exists() else 0.
    left=max(0.,limit-used)
    stageinfo=dict(status="budget_already_spent",native_s=0.,native_upper=upper,native_lower=lower,nodes=0)
    if left>.1 and lower<upper-r.EPS:
        plan=r.capacity(cfg,upper+1e-6)
        x=r.v.model.Integrated(replace(cfg,max_pairs=plan["pairs"],max_cycles=plan["cycles"]))
        m=x.model
        try:
            stage_limit=min(left,stop) if stop is not None else left
            r.v.quadratic.cell.scip_settings(m,dict(n=x.N,seed=1,seconds=stage_limit,gap=0),out)
            m.setRealParam("limits/memory",4600.)
            m.setRealParam("numerics/feastol",1e-6)
            strengthen(x,plan,raw,upper)
            m.addCons(x.cmax>=lower,name="registered_global_makespan_lower")
            m.setObjective(x.cmax,"minimize")
            native=m.getVars(transformed=False)
            warm=r.v.quadratic.cell.attach(x,vals)
            r.checked(m.addSol(warm),"Rejected checked D3 warm schedule")
            scip=r.v.scip
            trace=out/"trace.json"
            events=r.read(trace) if trace.exists() else []

            def capture(sol):
                nonlocal upper,incumbent
                if sol is None or m.getSolObjVal(sol)>=upper-r.EPS:
                    return
                doc,values,replay=checked_candidate(x,sol,native,raw,cfg)
                improved=r.metrics(doc)["cmax"]
                if improved<upper-r.EPS:
                    incumbent=r.receipt(out/"incumbent",doc,values,replay,
                                        dict(id="D3",objective="f_A",arm="A",bound=lower,seed=1,scope="all improving schedules"))
                    upper=improved
                    events.append(dict(upper=upper,used=used+m.getSolvingTime(),sha256=incumbent["schedule_sha256"]))
                    r.save(trace,events)

            class Observer(scip.Eventhdlr):
                def eventinit(self):
                    self.model.catchEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
                def eventexit(self):
                    self.model.dropEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
                def eventexec(self,event):
                    if event.getType()==scip.SCIP_EVENTTYPE.BESTSOLFOUND:
                        capture(self.model.getBestSol())

            m.includeEventhdlr(Observer(),"independent_d3","strict makespan improvements and global bounds")
            t=time.time()
            r.save(out/"live.json",dict(prior=used,limit=limit,started=t,active=True))
            m.optimize()
            native_time=m.getSolvingTime()
            used=min(limit,used+native_time)
            r.save(out/"live.json",dict(prior=used,limit=limit,started=time.time(),active=False))
            r.save(clock,dict(used=used))
            status=str(m.getStatus())
            r.checked(status not in ("infeasible","unbounded","inforunbd") and m.getBestSol() is not None,"Contradictory status")
            capture(m.getBestSol())
            final_dual=m.getDualbound()
            r.checked(final_dual<=upper+r.EPS,"Final original-space dual bound exceeds the verified incumbent")
            lower=max(lower,min(final_dual,upper))
            r.save(saved,dict(lower=lower))
            stageinfo=dict(status=status,native_s=native_time,native_upper=m.getPrimalbound(),native_lower=m.getDualbound(),
                           nodes=m.getNTotalNodes(),lp_iterations=m.getNLPIterations(),sublevel=plan,
                           model_rows=x.original_dimensions["constraints"],variables=x.original_dimensions["variables"],
                           structurally_fixed_variables=0,objective="f_A",seed=1)
        finally:
            m.freeProb()
    history=out/"history.json"
    attempts=r.read(history) if history.exists() else []
    attempts.append(stageinfo)
    r.save(history,attempts)
    if stop is not None and used<limit-.1 and upper-lower>r.EPS:
        return
    data=r.read(r.JMS/incumbent["schedule"])
    values=r.v.quadratic.cell.values(r.JMS/incumbent["assignment"])
    audit=r.audit(data,values)
    r.save(out/"result.json",dict(case="D3",scope=protocol()["scope"],initial_sha256=starting["schedule_sha256"],
                                  incumbent=incumbent["schedule"],incumbent_sha256=incumbent["schedule_sha256"],
                                  unchanged=incumbent["schedule_sha256"]==starting["schedule_sha256"],seed=1,
                                  metrics=r.metrics(data),global_lower=lower,global_gap=(upper-lower)/lower,
                                  total_native_s=used,total_nodes=sum(s["nodes"] for s in attempts),history=attempts,replay=audit))


def alive(info):
    if not info or not psutil.pid_exists(info["pid"]):
        return False
    try:
        return abs(psutil.Process(info["pid"]).create_time()-info["created"])<.1
    except psutil.NoSuchProcess:
        return False


def supervise(out,limit,stop):
    out.mkdir(parents=True,exist_ok=True)
    lock=(out/"controller.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        print("Existing D3 supervisor is active.",flush=True)
        return
    proto=protocol()|dict(budget_s=limit)
    pr=out/"protocol.json"
    if pr.exists():
        existing=r.read(pr)
        if existing!=proto:
            old=out/"source_at_launch/d3_full.py"
            r.checked((out/"result.json").exists() and old.exists() and r.sha(old)==existing["code"] and
                      (existing|{"code":proto["code"]})==proto,
                      "D3 input or protocol changed")
    else:
        r.save(pr,proto)
    if (out/"result.json").exists():
        result=r.read(out/"result.json")
        r.checked(r.sha(r.JMS/result["incumbent"])==result["incumbent_sha256"],"Changed completed schedule")
        print("Previously validated D3 run complete.",flush=True)
        return
    launch=out/"launch.json"
    prev=r.read(launch) if launch.exists() else {}
    proc=None
    if not alive(prev):
        args=[sys.executable,"-B","-u",str(Path(__file__).resolve()),"--worker","--out",str(out),"--limit",str(limit)]
        if stop is not None:args+=["--stop",str(stop)]
        with (out/"console.log").open("ab") as f:
            proc=subprocess.Popen(args,stdout=f,stderr=f)
        prev=dict(pid=proc.pid,created=psutil.Process(proc.pid).create_time(),started=time.time())
        r.save(launch,prev)
    now=time.monotonic()
    status=out/"status.json"
    prior=r.read(status)["elapsed_s"] if status.exists() else 0.
    while True:
        done=(out/"result.json").exists()
        live=r.read(out/"live.json") if (out/"live.json").exists() else {}
        spent=r.read(out/"clock.json")["used"] if (out/"clock.json").exists() else 0.
        if live.get("active") and live["started"]>=prev["started"] and alive(prev):
            spent=min(limit,live["prior"]+time.time()-live["started"])
            r.save(out/"clock.json",dict(used=spent))
        elapsed=prior+time.monotonic()-now
        left=0. if done else max(0.,limit-spent)+5.
        running=alive(prev)
        paused=not done and not running and stop is not None and (out/"history.json").exists()
        failed=not done and not running and not paused
        s=dict(done=int(done),failed=int(failed),paused=paused,elapsed_s=elapsed,estimated_remaining_s=left,
               estimated_total_s=elapsed+left,cumulative_optimizer_s=spent,limit_s=limit,
               active_stage="completed" if done else "unrestricted makespan SCIP",basis="single worker; remaining native allocation plus about 5 seconds for full replay")
        r.save(status,s)
        print(f"D3 {int(done)}/1 done, {int(failed)} failed, elapsed {elapsed:.0f}s, optimizer {spent:.1f}/{limit:.0f}s, total ~{elapsed+left:.0f}s, remaining ~{left:.0f}s",flush=True)
        if failed:raise RuntimeError("See D3 console.log")
        if done or paused:return
        time.sleep(1)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out",type=Path,default=OUT)
    p.add_argument("--worker",action="store_true")
    p.add_argument("--limit",type=float,default=LIMIT)
    p.add_argument("--stop",type=float)
    opt=p.parse_args()
    (solve if opt.worker else supervise)(opt.out.resolve(),opt.limit,opt.stop)
