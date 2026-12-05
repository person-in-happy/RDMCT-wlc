"""Integrate a completed uncapped-structure D3 primary and re-pair B only after a strict improvement."""
import math
import re

import d3_full
import run as r


def endpoint(out):
    search=r.read(out/"result.json")
    attempts=r.read(out/"history.json")
    logs=(out/"solver.log").read_text(encoding="utf8",errors="replace")
    native=re.findall(r"(?m)^Dual Bound\s*:\s*([+-]?[.\dEe+-]+)",logs)
    reported_dual=attempts[-1]["native_lower"]
    r.checked((bool(native) and math.isclose(float(native[-1]),reported_dual,rel_tol=1e-9))
              or (not native and reported_dual<=-1e19),
              "Native terminal dual does not agree with the archived SCIP log")
    incumbent=search["metrics"]["cmax"]
    bounds=[s["native_lower"] for s in attempts if -1e19<s["native_lower"]]
    r.checked(all(b<=incumbent+r.EPS for b in bounds),"Contradictory closed-attempt dual")
    lower=min(incumbent,max([d3_full.initial()["bound"],*bounds]))
    if search["global_lower"]!=lower:
        original=out/"source_at_launch/result.json"
        r.checked(original.exists() and r.read(original)==search,"Missing unchanged pre-correction receipt")
        search.update(global_lower=lower,global_gap=(incumbent-lower)/lower,
                      bound_provenance=dict(original_certificate=d3_full.initial()["bound_evidence"][-1],
                                            native_history=r.sha(out/"history.json"),terminal_log=r.sha(out/"solver.log"),
                                            correction="Excluded transient transformed-stage callback bounds. Recomputed from the certified input and completed native original-space bounds."))
        r.save(out/"result.json",search)
        r.save(out/"bound.json",dict(lower=lower))
    return search


def main():
    out=d3_full.OUT
    search=endpoint(out)
    previous=r.read(r.OUT/"D3/done.json")
    a0=d3_full.initial()
    r.checked(search["initial_sha256"]==a0["schedule_sha256"],"Global search has a different warm start")
    source=r.JMS/search["incumbent"]
    r.checked(r.sha(source)==search["incumbent_sha256"],"Changed global endpoint")
    r.checked(search["replay"]["physical"]["valid"],"Missing physical audit")
    baseline=out/"before_global_search.json"
    if not baseline.exists():
        r.checked(previous["methods"]["A"]["schedule_sha256"]==a0["schedule_sha256"],"Unexpected prior D3 results")
        r.save(baseline,previous)
    original=r.read(baseline)
    result=dict(original)
    methods=dict(original["methods"])
    note=dict(result=r.rel(out/"result.json"),sha256=r.sha(out/"result.json"),
              full_structure_search=True,global_lower=search["global_lower"],global_gap=search["global_gap"],
              used_s=search["total_native_s"],nodes=search["total_nodes"],unchanged=search["unchanged"])
    if search["unchanged"]:
        r.checked(search["metrics"]==a0["metrics"],"Same schedule returned with different metrics")
        methods["A"]=dict(methods["A"],free_structure_refinement=note,bound=search["global_lower"],
                          bound_evidence=[*methods["A"]["bound_evidence"],note["result"]])
    else:
        handoff=r.restore(out/"incumbent")
        r.checked(handoff["metrics"]["cmax"]<a0["metrics"]["cmax"]-r.EPS,"Tie must retain the first makespan schedule")
        methods["A"]=dict(handoff,bound=search["global_lower"],free_structure_refinement=note,
                          scalar_initial=original["methods"]["A"],bound_evidence=[note["result"]])
        for arm,stages in r.STAGES.items():
            latest=handoff
            history=[]
            for domain,allocation in stages:
                dest=out/"repaired_pair"/arm/domain
                if (dest/"result.json").exists():
                    rec=r.restore(dest)
                    r.checked(rec["stage"]["input_sha256"]==latest["schedule_sha256"],"Changed paired handoff")
                else:
                    rec=r.optimize(dest,latest,domain,allocation,original["table2"]["g_B"],handoff)
                history.append(rec["stage"])
                latest=rec
            methods[arm]=dict(latest,history=history,handoff_sha256=handoff["schedule_sha256"],
                              stage_A_stop="independent free primary attained Table 2 gap",
                              actual_policy_calls=0,seed=1)
    result["methods"]=methods
    r.save(r.OUT/"D3/done.json",result)
    r.publish(r.OUT)
    print("D3 strict improvement:",not search["unchanged"],"global gap:",search["global_gap"])


if __name__=="__main__":
    main()
