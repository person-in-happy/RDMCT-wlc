"""Audit the paired stopping decisions and summarize every setting in the two budgets."""
from itertools import product

from extend import BASE, OUT, EXTRA, RECIPE, original, parent_case, read, save, sha

LEVELS = (.1,.01,.0001)
TOL = 1e-4


def choose(rows):
    best_a = min(r["f_A"] for r in rows)
    tied_a = [r for r in rows if r["f_A"]<=best_a+TOL]
    best_b = min(r["f_B"] for r in tied_a)
    tied = [(r["g_A"],r["g_B"]) for r in tied_a if r["f_B"]<=best_b+TOL]
    selected = [p for p in tied if not any(q!=p and q[0]>=p[0] and q[1]>=p[1] for q in tied)]
    return dict(f_A=best_a,f_B=best_b,selected=selected,ties=tied,
                primary_hits=sum(r["primary_status"]=="gap_met" for r in rows),
                secondary_hits=sum(r["secondary_status"]=="gap_met" for r in rows))


def numbers(folder):
    cfg = read(folder/"config.json")
    proof = read(folder/"global_bound.json")
    w = proof["chamber_window_witness"]
    # Independently strengthen only the j=0 front-first pure-chain terminal tail.
    assert cfg["rotation"]==2 and all(p["4x1"]==0 for p in cfg["load_ports"].values())
    route = (2*cfg["handling"]+cfg["vtr_travel"]+cfg["vent"]
             +2*cfg["atr_handling"]+cfg["atr_travel"])
    assert w["drop_latest_finishes"]==0 and w["return_tail_s"]==route==40
    improved=w["earliest_start_s"]+w["minimum_window_span_s"]+w["return_tail_s"]+cfg["rotation"]
    assert improved==proof["lower"]+2 and improved>1.0001*proof["lower"]
    rows=read(folder/"grid.json")
    assert len(rows)==9 and {(r["g_A"],r["g_B"]) for r in rows}==set(product(LEVELS,repeat=2))
    state=read(folder/"case.json")
    last=state["trace"][-1]
    for r in rows:
        eligible=next((t for t in state["trace"] if original.met((t["f_A"]-proof["lower"])/proof["lower"],r["g_A"])),None)
        hand=eligible or last
        assert hand["schedule"]==r["handoff_sha256"] and abs(hand["f_A"]-r["handoff_f_A"])<1e-7
        assert (eligible is not None)==(r["primary_status"]=="gap_met")
        assert abs(r["actual_A_gap"]-(hand["f_A"]-proof["lower"])/proof["lower"])<1e-10
    windows=state["window_records"]
    return dict(**choose(rows), last_A=last["f_A"],last_gap=last["achieved_gap"],
                recorded_A_solver_s=sum(x["wall_s"] for x in windows.values()),window_count=len(windows),
                frozen_lower=proof["lower"],diagnostic_lower=improved), rows,state


def main():
    proto=read(OUT/"protocol.json")
    assert read(OUT/"status.json")["verified"]
    assert read(OUT/"validation.json")["csv_sha256"]==sha((OUT/"threshold_cells.csv").read_bytes())
    assert proto["sweeps"][2:]==[list(s) for s in EXTRA]
    for name,checksum in proto["parent_files_sha256"].items():
        assert sha((BASE/name).read_bytes())==checksum
    cases=[]
    for ident,n in (("E2",50),("F2",75),("G2",100)):
        baseline=parent_case(n)
        ext=OUT/baseline.name
        a,old,prior=numbers(baseline)
        b,new,current=numbers(ext)
        assert read(baseline/"config.json")==read(ext/"config.json")
        assert read(baseline/"global_bound.json")==read(ext/"global_bound.json")
        assert current["trace"][:len(prior["trace"])]==prior["trace"]
        assert all(current["window_records"][k]==v for k,v in prior["window_records"].items())
        assert all(current["secondary"][k]==v for k,v in prior["secondary"].items())
        for i in range(2,6):
            assert all(f"sweep{i}_{j}" in current["completed_steps"] for j in range(len(current[f"sweep{i}"])))
        olds={(r["g_A"],r["g_B"]):r for r in old}
        news={(r["g_A"],r["g_B"]):r for r in new}
        paired=[]
        for key in product(LEVELS,repeat=2):
            o,m=olds[key],news[key]
            if o["primary_status"]=="gap_met":
                assert o["handoff_sha256"]==m["handoff_sha256"]
            if o["handoff_sha256"]==m["handoff_sha256"]:
                assert o["schedule_sha256"]==m["schedule_sha256"]
            paired.append(dict(g_A=key[0],g_B=key[1],old=o,new=m))
        cases.append(dict(id=ident,n=n,old=a,new=b,cells=paired))
        print(ident, "old", a, "new", b,flush=True)
    save(OUT/"paired_summary.json",dict(tolerance=TOL,scope="same-instance paired budget extension",cases=cases,
         baseline_grid_sha256=sha((BASE/"threshold_cells.csv").read_bytes()),
         extension_grid_sha256=sha((OUT/"threshold_cells.csv").read_bytes())))


if __name__=="__main__":
    main()
