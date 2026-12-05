"""Solve each scalar objective from the registered discrete template without supplying its times."""
from dataclasses import replace


def solve(api, data, vals, arm, lower, folder):
    v = api.v
    cfg = v.Config(**data["config"])
    pairs = max(len([w for w in data["jobs"] if w["product"]]), 1+max(p["id"] for p in data["pairs"]))
    cycles = 1+max(q["index"] for q in data["cycles"])
    x = v.model.Integrated(replace(cfg, max_pairs=pairs, max_cycles=cycles))
    m = x.model
    folder.mkdir(parents=True,exist_ok=True)
    try:
        v.quadratic.cell.scip_settings(m,dict(n=x.N,seed=1,seconds=None,gap=0.),folder)
        m.setRealParam("numerics/feastol",1e-8)
        native = m.getVars(transformed=False)
        for var in native:
            if var.vtype()!="CONTINUOUS":
                choice = round(vals.get(var.name,0))
                m.chgVarLb(var,choice)
                m.chgVarUb(var,choice)
        if arm=="A":
            objective=x.cmax
        else:
            # The auxiliary initial values constructed by objective_terms are discarded.
            # No continuous primal solution, prescribed residence, or return-time cap is loaded.
            objective,_ = v.quadratic.objective_terms(x,vals,fixed=True)
        m.setObjective(objective,"minimize")
        m.optimize()
        best=m.getBestSol()
        api.checked(best is not None, "Independent scalar search returned no solution")
        actual=x.result(solution=best)
        actual["config"]=data["config"]
        met=api.metrics(actual)
        observed=met["cmax" if arm=="A" else "secondary"]
        api.checked(abs(m.getPrimalbound()-observed)<api.EPS, "Scalar objective differs from decoded events")
        ans={var.name:m.getSolVal(best,var) for var in native}
        ans[x.cmax.name]=actual["cmax"]=met["cmax"]
        q_full=2*sum(sum(z.values())+z.get("2x2",0) for z in cfg.load_ports.values())
        if x.Q<q_full:
            for c in cfg.chambers:
                ans[f"empty_boundary_{c}_{x.Q}"]=cfg.horizon
        proof=api.audit(actual,ans)
        result=dict(discrete_template="all noncontinuous original assignment variables, including synchronization and order",
                    fixed_continuous_variables=0, continuous_warm_start=False, cap=None,
                    minimized=arm, secondary_tie_break=False, status=str(m.getStatus()), wall_limit_s=None,
                    native_s=m.getSolvingTime(), local_lower=m.getDualbound(), global_lower=lower,
                    global_gap=max(0.,observed-lower)/lower, nodes=m.getNTotalNodes(), random_seed=1)
        api.checked(observed+api.EPS>=lower,"Attained scalar objective is below its global lower bound")
        if arm=="B":
            api.checked(abs(observed-lower)<api.EPS,"The fresh free-time solution must attain the uncapped global process bound")
        return actual,ans,proof,result
    finally:
        m.freeProb()
