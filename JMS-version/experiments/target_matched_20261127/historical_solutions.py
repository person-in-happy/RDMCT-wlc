"""Replay published historical schedules for reuse and keep search times attached to their original runs."""
import argparse
import csv
import gzip
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
RESULTS = JMS / "results"
DEFAULT = RESULTS / "target_matched_20261127" / "historical_solutions.json"
sys.path.insert(0, str(HERE.parent / "terminal_unload_20261125"))
from replay_events import raw_objectives, validate

CASES = ("n2_h3", "n4_h3", "n8_h3", "n16_h3", "n16_h10", "n4_h10")
EPS = 1.001e-6


def load(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def relative(path):
    return path.resolve().relative_to(JMS).as_posix()


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def source_schedules():
    """Indexed archived results, complete 240-second endpoints, Pareto points and physical witness exports."""
    for name in ("square_table4_20261125", "table4_extended16_20261125"):
        for row in load(RESULTS/name/"publication.json")["records"]:
            yield JMS/row["schedule_path"], row["schedule_sha256"], None, name
    old5 = RESULTS/"square_residence_20261125/table5/table5_seeds.csv"
    for row in csv_rows(old5):
        suffix = f"s{row['seed']}/{row['arm']}"
        yield JMS/row["source"]/"schedule.json", row["schedule_sha256"], None, "old_table5/"+suffix
    for name in ("pareto_publication_20261125/sample_union.csv",
                 "pareto_square_20261125/all_observations.csv",
                 "pareto_scales_20261125/all_observations.csv"):
        for row in csv_rows(RESULTS/name):
            yield JMS/row["schedule"], row["sha256"], None, name
    capped = RESULTS/"table4_comparators_20261127/cells"
    for file in sorted(capped.glob("*/result.json")):
        result = load(file)
        endpoint = file.parent/result["endpoint"]
        if digest(endpoint) != result["endpoint_sha256"]:
            raise ValueError(f"Historical result endpoint changed at {file}")
        source = "240s/"+file.parent.name
        yield endpoint.with_name("schedule.json.gz"), load(endpoint)["hashes"]["schedule.json.gz"], None, source
        front = file.with_name("nsga_front.json.gz")
        if front.exists():
            sha = digest(front)
            for i in range(len(load(front)["front"])):
                yield front, sha, i, source+"/front"
    for path in sorted(capped.glob("*/artifacts/*/endpoint.json")):
        endpoint=load(path)
        if "schedule.json.gz" in endpoint["hashes"]:
            yield path.with_name("schedule.json.gz"),endpoint["hashes"]["schedule.json.gz"],None,"240s_checkpoint/"+path.parents[2].name
    for name in ("terminal_unload_20261125", "chamber_wait_20261126", "table4_extended16_20261125",
                 "pareto_scales_20261125", "table3_mixed16_20261125","table3_mixed8_20261125",
                 "square_grid_20261125","residence_objective_20261125","table4_one_percent_20261124",
                 "table5_matched_target_20261124","square_table4_20261125"):
        for path in sorted((RESULTS/name).rglob("schedule.json")):
            yield path, None, None, name


def target_configs():
    result = {case:load(RESULTS/"lex_campaign_20261127/inputs"/case/"schedule.json")["config"]
              for case in CASES if case != "n4_h10"}
    old = csv_rows(RESULTS/"square_residence_20261125/table5/table5_seeds.csv")[0]
    result["n4_h10"] = load(JMS/old["source"]/"schedule.json")["config"]
    return result


def job_scope(config):
    # max_pairs and max_cycles are internal enumeration capacities. Every actual
    # event must fit the target time horizon, including resets of occupied load-lock slots.
    return {k:v for k,v in config.items() if k not in {"max_pairs","max_cycles","horizon","cleaning_interval"}}


def transferred(raw, cfg):
    return dict(raw, config=dict(raw["config"], horizon=cfg["horizon"], cleaning_interval=cfg["cleaning_interval"]))


def replay(raw, case, cfg):
    if job_scope(raw["config"]) != job_scope(cfg):
        return None
    data = transferred(raw, cfg)
    events = data["events"]
    turns = [e for e in events if e["name"].startswith("rot_priority_")]
    if case == "n4_h10" and turns:
        return None
    jobs = {j["identity"] for j in data["jobs"] if j["product"]}
    cycles = {(c["chamber"],c["index"]):c for c in data["cycles"]}
    members = {p["id"]:set(p["members"]) for p in data["pairs"]}
    unloads = {e["pair"]:e for e in events if e["kind"]=="pair_unload"}
    named = {e["name"]:e for e in events}
    for turn in turns:
        c, i = turn["chamber"], turn["cycle"]
        cycle=cycles[c,i]
        front=cycle["front"]
        rear,=set(cycle["pairs"])-{front}
        chain=[cycle,turn,unloads[rear],named[f"rot_after_{c}_{i}"],unloads[front]]
        if (members[front] & jobs or not members[rear] & jobs
                or any(a["end"]>b["start"]+2e-4 for a,b in zip(chain,chain[1:]))):
            return None
    latest=max([e["end"] for e in events]+[c["end"] for c in data["cycles"]]
               +[e["end"]+cfg["upper_reset"] for e in events if e["kind"]=="source_pick" and e["location"]=="U"]
               +[e["end"]+cfg["lower_reset"] for e in events if e["kind"]=="lower_pick"])
    if latest>cfg["horizon"]+2e-4:
        return None
    validation=validate(data)
    if not validation["valid"]:
        return None
    score=raw_objectives(data)
    if (not all(math.isfinite(v) for v in score.values())
            or abs(score["cmax"]-validation["product_return_cmax"])>2e-4):
        raise ValueError("Event score and physical replay disagree")
    return dict(f_A=score["cmax"],f_B=score["secondary"],checks=validation["checks"],
                end_with_resets=latest,priority_turns=len(turns))


def rebuild(record, case, cfg=None):
    """Materialize one catalogued feasible warm-start candidate with its target H and horizon."""
    path=JMS/record["schedule"]
    if digest(path)!=record["sha256"]:
        raise ValueError(f"Changed historical schedule at {path}")
    data=load(path)
    if record["front_index"] is not None:
        data=data["front"][record["front_index"]]["schedule"]
    cfg=cfg or target_configs()[case]
    measured=replay(data,case,cfg)
    if (not measured or abs(measured["f_A"]-record["f_A"])>2e-4
            or abs(measured["f_B"]-record["f_B"])>2e-4):
        raise ValueError("Replayed candidate no longer matches its evidence row")
    result={k:data[k] for k in ("events","cycles","pairs","jobs")}
    if "schema" in data:
        result["schema"]=data["schema"]
    result.update(config=dict(cfg),cmax=measured["f_A"],solutions=1,status="replayed_historical_witness")
    return result


def inventory():
    configs=target_configs()
    sources=defaultdict(list)
    digests={}
    seen=set()
    rows=defaultdict(list)
    for path,expected,index,origin in source_schedules():
        path=path.resolve()
        if path not in digests:
            digests[path]=digest(path)
        h=digests[path]
        if expected and h!=expected:
            raise ValueError(f"Source index and schedule digest disagree at {path}")
        key=relative(path),index
        if origin not in sources[key]:
            sources[key].append(origin)
        if key in seen:
            continue
        seen.add(key)
        raw=load(path)
        if index is not None:
            raw=raw["front"][index]["schedule"]
        for case,cfg in configs.items():
            measured=replay(raw,case,cfg)
            if measured:
                rows[case].append(dict(schedule=key[0],sha256=h,front_index=index,
                                       original_H=raw["config"]["cleaning_interval"],
                                       original_horizon=raw["config"]["horizon"],**measured))
    cases={}
    for case,group in rows.items():
        for row in group:
            row["sources"]=sources[row["schedule"],row["front_index"]]
        minimum=min(r["f_A"] for r in group)
        tied=[r for r in group if r["f_A"]<=minimum+EPS]
        best=min(tied,key=lambda r:(r["f_B"],r["f_A"]))
        cases[case]=dict(eligible_rows=len(group),best_within_primary_tolerance=best,feasible=group)
    path=RESULTS/"square_residence_20261125/table5/table5_seeds.csv"
    clocks=[]
    for r in csv_rows(path):
        clocks.append(dict(seed=int(r["seed"]),method=r["arm"],f_A=float(r["f_A"]),f_B=float(r["f_B"]),
                           original_elapsed=float(r["used_s"]),original_budget=float(r["budget_s"]),
                           schedule=r["source"]+"/schedule.json",sha256=r["schedule_sha256"],
                           original_certificate_sha256=r["certificate_sha256"]))
    return dict(scope="Archived published table, Pareto, 240-second and physical witness collections",
                sources_checked=len(seen),cases=cases,old_table5_original_protocol=clocks,
                original_table5_csv_sha256=digest(path),
                timing_rule="Catalogued event schedules provide feasible solutions. Original elapsed values apply to their source protocol. First-hit times require the same instance, starting point, method, seed, budget and contemporaneous first-hit evidence.",
                injection_rule="A common pre-existing archive can initialize a newly declared cohort. Existing trajectories keep their original initialization and charged times. No first-hit time is inferred from a stored schedule alone.",
                validation="Physical event replay and target horizon/cleaning rules; original model-row certificates retain their source scope. Native admission should validate its lifted assignment.")


def certify_original_model(registry, directory):
    """Reconstruct a full original Model D assignment at the historical table-5 time horizon."""
    from dataclasses import replace
    from grippers import HANDS
    from model import Config, Integrated
    from seed import constrain_seed, normalize_schedule, release_fixed
    from solver import objective_terms
    from scip_imports import scip

    key="n4_h10"
    best=registry["cases"][key]["best_within_primary_tolerance"]
    cfg=replace(Config(**target_configs()[key]),max_cycles=0,max_pairs=0)
    schedule=normalize_schedule(cfg,rebuild(best,key))
    x=Integrated(cfg)
    m=x.model
    m.hideOutput()
    try:
        m.setIntParam("lp/threads",1)
        m.setIntParam("parallel/maxnthreads",1)
        m.setIntParam("limits/solutions",1)
        m.setRealParam("limits/time",60.)
        m.setRealParam("numerics/feastol",1e-7)
        fixed=constrain_seed(x,schedule,times=True)
        for job in schedule["jobs"]:
            for leg in ("in","out"):
                v=x.vtr_hands[job["name"]+"_"+leg,HANDS.index(job["vtr_hand_"+leg])]
                fixed.append((v,v.getLbOriginal(),v.getUbOriginal()))
                m.chgVarLb(v,1); m.chgVarUb(v,1)
        m.optimize()
        sol=m.getBestSol()
        if sol is None:
            raise ValueError("No complete original Model D assignment for the selected archive witness")
        vals={v.name:m.getSolVal(sol,v) for v in m.getVars(transformed=False)}
        m.freeTransform()
        release_fixed(m,fixed)
        objective,extra=objective_terms(x,vals,False)
        m.setObjective(objective,"minimize")
        vals.update(extra)
        sol=m.createOrigSol()
        for v in m.getVars(transformed=False):
            m.setSolVal(sol,v,vals.get(v.name,0.))
        if not m.checkSol(sol,original=True,completely=True,printreason=False):
            raise ValueError("The archived assignment violates the original model after all temporary fixes are released")
        decoded=x.result(solution=sol)
        measured=replay(decoded,key,target_configs()[key])
        events={e["name"]:e for e in decoded["events"]}
        if (not measured or set(events)!={e["name"] for e in schedule["events"]}
            or any(events[e["name"]]["location"]!=e["location"] or any(
                abs(events[e["name"]][k]-e[k])>2e-4 for k in ("start","end")) for e in schedule["events"])
            or abs(m.getSolObjVal(sol)-best["f_B"])>2e-4 or abs(measured["f_A"]-best["f_A"])>2e-4):
            raise ValueError("Reconstructed original events or objective differ from the source")
        directory.mkdir(parents=True,exist_ok=True)
        path=directory/"assignment.json.gz"
        data=json.dumps({v.name:m.getSolVal(sol,v) for v in m.getVars(transformed=False) if m.getSolVal(sol,v)},
                        sort_keys=True,allow_nan=False).encode()
        path.write_bytes(gzip.compress(data,mtime=0))
        record=dict(case=key,model="Original Model D; conventional front-first unload; no fixed-event bounds in final check",
                    horizon=cfg.horizon,cleaning_interval=cfg.cleaning_interval,full_original_domain=True,
                    replayed_rows=m.getNConss(transformed=False),physical_replay=measured,objective=m.getSolObjVal(sol),
                    schedule=best["schedule"],schedule_sha256=best["sha256"],front_index=best["front_index"],
                    assignment_sha256=digest(path),native_class=Integrated.__module__,pyscipopt=scip.__version__)
        (directory/"record.json").write_text(json.dumps(record,indent=2)+"\n",encoding="utf8")
        m.freeSol(sol)
        return record
    finally:
        m.freeProb()


def certify_known_optimum(directory):
    native=load(directory/"record.json")
    archive=RESULTS/"pareto_square_20261125"
    source=archive/"certificate.json"
    proof=load(source)
    original=RESULTS/"pareto_scales_20261125"
    cfg=target_configs()["n4_h10"]
    confirmed=[]
    for point,part in zip(proof["four_complete"]["10"],("short397","417_pinned")):
        witness=original/"four_native_H10"/part/"schedule.json"
        data=load(witness)
        scope=dict(data["config"])
        horizon=scope.pop("horizon")
        if (digest(witness)!=point["schedule_sha256"] or horizon<cfg["horizon"]
                or scope!={k:v for k,v in cfg.items() if k!="horizon"}):
            raise ValueError("Historical complete front refers to a different physical domain")
        confirmed.append([point["metrics"]["cmax"],point["metrics"]["secondary"]])
    text=original/"four_bound/proof.md"
    left=original/"four_bound/2_0.json"
    right=original/"four_bound/3_0.json"
    bound=RESULTS/"mixed_controls_20261122/grid4/mixed__0p01pct/A/primary.json"
    lower=load(bound)["record"]
    if (digest(source)!=load(archive/"validation.json")["proof_sha256"]
            or digest(text)!=proof["four_source_proof_sha256"]
            or digest(left)!=proof["four_projection_sha256"]
            or [load(p)["lower"] for p in (left,right)]!=[417,447]
            or lower["status"]!="OPTIMAL" or lower["lower"]!=397
            or confirmed!=[[397,3.5],[417,3.46875]]
            or abs(native["physical_replay"]["f_A"]-397)>EPS
            or abs(native["objective"]-3.5)>EPS):
        raise ValueError("Archived complete-front certificate or new native witness disagrees")
    report=dict(case="n4_h10",legacy_front_first_only=True,known_lexicographic_optimum=confirmed[0],
                certified_broader_horizon=horizon,target_horizon=cfg["horizon"],
                argument="The broader conventional-unload domain precludes any lexicographically better pair; a checked original-model witness attains the same point in the target domain.",
                source_hashes={relative(p):digest(p) for p in (source,text,left,right,bound,directory/"record.json")})
    (directory/"lex_optimum.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf8")
    return report


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=DEFAULT)
    parser.add_argument("--verify-legacy",action="store_true",help="Certify the best registered n4_h10 witness in original Model D and exit")
    args=parser.parse_args()
    if args.verify_legacy:
        directory=args.output.parent/"historical_n4_h10_native"
        print(json.dumps(certify_original_model(load(args.output),directory)))
        print(json.dumps(certify_known_optimum(directory)))
        sys.exit(0)
    result=inventory()
    args.output.parent.mkdir(parents=True,exist_ok=True)
    tmp=args.output.with_suffix(".tmp")
    tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf8")
    tmp.replace(args.output)
    for key,c in result["cases"].items():
        winner=c["best_within_primary_tolerance"]
        print(key,c["eligible_rows"],winner["f_A"],winner["f_B"],winner["schedule"])
