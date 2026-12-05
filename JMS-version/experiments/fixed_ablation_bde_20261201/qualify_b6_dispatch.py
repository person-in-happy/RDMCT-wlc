"""Cross-check the native selector, return order and original LP on the formal B6 seed-1 inputs."""
import argparse
import csv
from dataclasses import replace
import json
import math
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
PILOT = JMS/"tmp/fixed_ablation_bde_dispatch_20261201"
OUT = JMS/"results/fixed_ablation_bde_r2_20261201/dispatch_qualification"


def legacy_check():
    from pyscipopt.scip import Cutsel
    from trial import Trial, native, metrics, save, digest
    from native_primary import b6_input, capacity, policy, strengthen
    ctx = Trial(PILOT/"legacy", "B6", 1, "full", 69., 10.)
    raw, _, _, _ = b6_input(ctx,False)
    _, values, _, _ = b6_input(ctx,True)
    dest = OUT/"legacy_full"
    dest.mkdir(parents=True,exist_ok=True)
    cap = math.ceil(metrics(raw)["cmax"]-1e-7)
    dims = capacity(ctx.cfg,cap)
    x = native.model.Integrated(replace(ctx.cfg,max_pairs=dims["pairs"],max_cycles=dims["cycles"]))
    m = x.model
    try:
        native.quadratic.cell.scip_settings(m,dict(n=4,seed=1,seconds=60,gap=0.),dest)
        m.setRealParam("limits/memory",1800.)
        m.setRealParam("numerics/feastol",1e-6)
        strengthen(x,dims,raw,cap)
        m.addCons(x.cmax >= ctx.lower-1e-7,name="published_global_lower")
        m.setObjective(x.cmax,"minimize")
        if not m.addSol(native.quadratic.cell.attach(x,values)):
            raise ValueError("Legacy B6 SPBS assignment rejected")
        agent,_ = policy(m,"full",1)
        class Count(Cutsel):
            calls=0
            def cutselselect(self,cuts,forcedcuts,root,maxnselectedcuts):
                self.calls+=1
                return dict(cuts=cuts,nselectedcuts=0,result=native.scip.SCIP_RESULT.DIDNOTRUN)
        counter=Count()
        m.includeCutsel(counter,"observe_cut_rounds","Count and defer to configured strategy",2000001)
        lp = dest/"native_original.lp"
        m.writeProblem(str(lp),verbose=False)
        m.setLongintParam("limits/nodes",1)
        m.optimize()
        stats = dest/"native_statistics.json"
        m.writeStatisticsJson(str(stats))
        plugins=json.loads(stats.read_bytes())["cutsel"]["plugins"]
        record=dict(case="B6",seed=1,arm="full",node_limit=1,scip_time_limit=60.,observer_calls=counter.calls,
                    learned_calls=agent.get_telemetry()["callback_calls"],native_cutsel_plugins=plugins,
                    native_lp_sha256=digest(lp),statistics_sha256=digest(stats))
        if not (counter.calls>0 and record["learned_calls"]==0 and plugins["manuscript_cutsel"]["calls"]==0):
            raise AssertionError(record)
        save(dest/"receipt.json",record)
    finally:
        m.freeProb()


def collect():
    from trial import ARMS, read, digest, save
    expected = read(JMS/"results/fixed_cut_b3_b6_20261201/matrix_reconstruction/B6_s1/matrix.json")["arms"]["full"]["lp_sha256"]
    legacy = read(OUT/"legacy_full/receipt.json")
    if legacy["native_lp_sha256"]!=expected:
        raise ValueError("Legacy matrix mismatch")
    summary={}
    for arm in ARMS:
        src=PILOT/"cells"/f"B6__s1__{arm}"
        p=read(src/"primary.json")
        dest=OUT/arm
        dest.mkdir(parents=True,exist_ok=True)
        for name in ("primary.json","result.json","trace.json"):
            shutil.copyfile(src/name,dest/name)
        for key in ("native_statistics","cut_decisions"):
            source=JMS/p[key]
            if digest(source)!=p[key+"_sha256"]:
                raise ValueError(f"Corrupt {key} for {arm}")
            shutil.copyfile(source,dest/source.name)
        plugins=p["cutsel_plugins"]
        if not(p["native_lp_sha256"]==expected and p["calls"]>0 and p["optional_selected"]>0):
            raise ValueError(f"Unverified selector or matrix for {arm}")
        if arm=="scip":
            assert "manuscript_cutsel" not in plugins and plugins["hybrid"]["calls"]==p["calls"]
            first=None
        else:
            assert plugins["manuscript_cutsel"]["calls"]==p["calls"]==p["policy_telemetry"]["callback_calls"]
            assert p["fallback_calls"]==0 and plugins["manuscript_cutsel"]["selected"]==p["optional_selected"]
            with (dest/"cut_decisions.csv").open(encoding="utf8",newline="") as f:
                rows=list(csv.DictReader(f))
            assert len(rows)==p["calls"]
            first=rows[0]["order_sha256"]
        summary[arm]=dict(calls=p["calls"],selected=p["optional_selected"],first_selection_sha256=first,
                          fallbacks=p["fallback_calls"],initial_cmax=p["initial_cmax"],decision_sha256=p["cut_decisions_sha256"])
    assert len({summary[a]["first_selection_sha256"] for a in ("hem","full","no_rerank")})==3
    assert summary["no_spbs"]["initial_cmax"] > summary["full"]["initial_cmax"]
    save(OUT/"B6_seed1.json",dict(case="B6",seed=1,qualification_only=True,common_lp_sha256=expected,
                                  original_observer_calls=legacy["observer_calls"],original_actual_calls=legacy["learned_calls"],
                                  new_methods=summary,first_stage_budget_s=69,second_stage_budget_s=10))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation",choices=("legacy","collect"))
    args=parser.parse_args()
    if args.operation=="legacy":
        legacy_check()
    else:
        collect()
