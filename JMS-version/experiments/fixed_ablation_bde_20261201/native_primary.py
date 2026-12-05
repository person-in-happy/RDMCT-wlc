"""Original front-first SCIP model for the small and medium paired cases."""
from dataclasses import asdict, replace
import math
import os
import sys
import time

from trial import HERE, JMS, TOL, audit_schedule, digest, metrics, native, read, rel, save
from bounds import capacity, strengthen
from large_endpoints import build_primary
from joint_algorithms import improve_skeleton


def policy(model, arm, seed):
    if arm=="scip":
        return None, dict(method="SCIP default", device="CPU")
    sys.path.insert(0,str(HERE.parent/"component_gap_restore_20261119"))
    from component import policy_on_cpu, POLICIES
    key={"full":"full","no_spbs":"full","hem":"hem_spbs","no_rerank":"no_rerank"}[arm]
    spec=POLICIES[key]
    agent, record=policy_on_cpu(model,spec[0],spec,seed,1)
    return agent,dict(method=spec[0],checkpoint=record["checkpoint"],checkpoint_sha256=digest(__import__("pathlib").Path(record["checkpoint"])),
                      device="CPU", features=spec[1],rerank=spec[-1])


def native_values(schedule,cfg):
    return {k:float(v) for k,v in native.sparse_witness(cfg,schedule).items()}


def b6_input(ctx, prepared):
    src=JMS/"results/four_gap_ablation_20261123/inputs"/f"s{ctx.seed}"/("prepared" if prepared else "raw")
    cert=read(src/"primary.json")
    assert digest(src/"schedule.json")==cert["schedule_sha256"] and digest(src/"assignment.json.gz")==cert["assignment_sha256"]
    data=read(src/"schedule.json")
    audit_schedule(data,ctx.cfg)
    return data,native.quadratic.cell.values(src/"assignment.json.gz"),float(cert["record"]["seconds"]),dict(source=rel(src),cert=digest(src/"primary.json"))


def checked_output(x, sol, cfg):
    data=x.result(solution=sol)
    data["config"]=asdict(cfg)
    physical=metrics(data)
    data["cmax"]=physical["cmax"]
    audit_schedule(data,cfg)
    return data


def prepare_native(ctx):
    if ctx.case in ("B3","B6"):
        if ctx.case=="B3":
            from b3_inputs import get_input
        else:
            get_input=b6_input
        raw, rawvals, charged, details=get_input(ctx,False)
        ctx.charge("raw_archive",charged)
        ctx.observe(raw,"A:common",detail=details)
        if ctx.arm=="no_spbs":
            return raw,rawvals,raw
        data,vals,total,details=get_input(ctx,True)
        ctx.charge("archived_spbs",max(0.,total-charged))
        ctx.observe(data,"A:SPBS",detail=details)
        return data,vals,raw

    def construct():
        data,meta=build_primary(ctx.cfg,width=4)
        return dict(schedule=data,meta=meta)
    raw,_=ctx.prepare_shared("neutral_width4",construct)
    data=raw["schedule"]
    ctx.observe(data,"A:common",detail={"beam_width":4})
    vals=native_values(data,ctx.cfg)
    if ctx.arm=="no_spbs":
        return data,vals,data

    def prepare():
        cfg=replace(ctx.cfg,max_pairs=1+max(p["id"] for p in data["pairs"]),
                    max_cycles=1+max(c["index"] for c in data["cycles"]))
        x=native.model.Integrated(cfg)
        try:
            tmp=ctx.base/"inputs"/ctx.case/f"s{ctx.seed}"/"spbs-log"
            tmp.mkdir(parents=True,exist_ok=True)
            native.quadratic.cell.scip_settings(x.model,dict(n=16,seed=ctx.seed,seconds=60),tmp)
            fixed={v.name:vals.get(v.name,0.) for v in x.model.getVars(transformed=False)}
            warm=native.quadratic.cell.attach(x,fixed)
            x.model.freeSol(warm)
            answer,levels=improve_skeleton(x,fixed,60.)
            warm=native.quadratic.cell.attach(x,answer)
            out=checked_output(x,warm,ctx.cfg)
            x.model.freeSol(warm)
        finally:
            x.model.freeProb()
        return dict(schedule=out,levels=levels)
    best,_=ctx.prepare_shared("native_spbs_60",prepare)
    ctx.observe(best["schedule"],"A:SPBS",detail=best["levels"])
    return best["schedule"],native_values(best["schedule"],ctx.cfg),data


def run(ctx):
    initial,values,raw=prepare_native(ctx)
    incumbent=read(ctx.best_path)
    if metrics(incumbent)["cmax"] < metrics(initial)["cmax"]-TOL:
        initial=incumbent
        values=native_values(initial,ctx.cfg)
    # Select the same integer capacities and the same strengthened rows for every arm.
    cap=math.ceil(metrics(raw)["cmax"]-1e-7)
    dimensions=capacity(ctx.cfg,cap)
    domain=replace(ctx.cfg,max_pairs=dimensions["pairs"],max_cycles=dimensions["cycles"])
    info=dict(case=ctx.case,seed=ctx.seed,arm=ctx.arm,raw_cmax=metrics(raw)["cmax"],
              initial_cmax=metrics(initial)["cmax"],domain=dimensions,global_lower=ctx.lower,
              lower_source=ctx.reference["evidence"],candidate_scope="All improving schedules within common raw cap")
    if ctx.budget_until(ctx.stage_a_s)<1 or ctx.best_values[0] <= ctx.lower+TOL:
        return dict(info,status="budget_or_global_bound",calls=0)
    path=ctx.out/f"primary_{time.time_ns()}"
    path.mkdir()
    x=native.model.Integrated(domain)
    m=x.model
    try:
        native.quadratic.cell.scip_settings(m,dict(n=ctx.reference["n"],seed=ctx.seed,seconds=ctx.stage_a_s,gap=0.),path)
        m.setRealParam("limits/memory",4600 if ctx.case=="D6" else 1800)
        m.setRealParam("numerics/feastol",1e-6)
        strengthen(x,dimensions,raw,cap)
        m.addCons(x.cmax >= ctx.lower-1e-7,name="published_global_lower")
        m.setObjective(x.cmax,"minimize")
        # Inactive suffix variables are lifted at a changed candidate boundary.
        warm=native.quadratic.cell.attach(x,values)
        if not m.addSol(warm):
            raise ValueError("Initial assignment rejected")
        agent,info["policy"]=policy(m,ctx.arm,ctx.seed)
        scip=native.scip
        from pyscipopt.scip import Cutsel
        class Count(Cutsel):
            calls=0
            def cutselselect(self,cuts,forcedcuts,root,maxnselectedcuts):
                self.calls+=1
                return dict(cuts=cuts,nselectedcuts=0,result=scip.SCIP_RESULT.DIDNOTRUN)
        count=Count()
        m.includeCutsel(count,"observe_cut_rounds","Count and defer to configured strategy",2000001)
        class Observer(scip.Eventhdlr):
            def eventinit(self):
                self.model.catchEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
            def eventexit(self):
                self.model.dropEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND,self)
            def eventexec(self,event):
                at=ctx.elapsed()
                sol=m.getBestSol()
                if sol is not None and at <= ctx.stage_a_s and m.getSolObjVal(sol)<ctx.best_values[0]-TOL:
                    try:
                        ctx.observe(checked_output(x,sol,ctx.cfg),"A:SCIP",at)
                    except (ValueError,AssertionError) as exc:
                        with (path/"rejected.log").open("a",encoding="utf-8") as f:
                            f.write(str(exc)+"\n")
        obs=Observer()
        m.includeEventhdlr(obs,"verified_primary","Time-stamped globally feasible incumbents")
        left=ctx.budget_until(ctx.stage_a_s)
        if left < .05:
            return dict(info,status="model_setup_used_budget",calls=0)
        m.setRealParam("limits/time",max(.02,left-.5))
        m.optimize()
        sol=m.getBestSol()
        if sol is not None and m.getSolObjVal(sol)<ctx.best_values[0]-TOL and ctx.elapsed()<=ctx.stage_a_s:
            ctx.observe(checked_output(x,sol,ctx.cfg),"A:SCIP:end")
        return dict(info,status=str(m.getStatus()),calls=count.calls,charged_at_return_s=ctx.elapsed(),
                    solver_seconds=m.getSolvingTime(),native_pdi=m.getPrimalDualIntegral(),global_dual=m.getDualbound(),
                    native_upper=m.getPrimalbound(),nodes=m.getNTotalNodes(),iterations=m.getNLPIterations(),
                    model_rows=x.original_dimensions["constraints"],variables=x.original_dimensions["variables"])
    finally:
        m.freeProb()
