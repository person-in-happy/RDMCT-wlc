"""Verify historical B6 first-1% references and recover their time-matched controls."""
import argparse
import csv
import json
import math
from pathlib import Path
import re

import stages
from trial import digest, read, save

HERE = Path(__file__).resolve().parent
PAPER = HERE.parents[1]
RES = PAPER/"results"
DEFAULT = RES/HERE.name/"B6_from_3c"
ARMS = ("full","no_rerank","no_spbs","hem","scip")
HUB = RES/"huber_residence_20261125/runs"
OLD = RES/"residence_objective_20261125/runs"
SQUARE = RES/"square_residence_20261125/table5"
REG = RES/"table5_one_percent_20261124/protocol.json"
TOL = 1e-4


def check(value, message):
    if not value:
        raise ValueError(message)


def name(seed, arm):
    return f"B6__s{seed}__{arm}"


def pin(evidence, path, expected=None):
    actual = digest(path)
    check(expected is None or actual == expected, f"Historical hash mismatch: {path}")
    evidence[str(path)] = actual
    return path


def initial(seed, arm, evidence):
    tag = "no_spbs" if arm=="no_spbs" else "full"
    group = "raw" if tag=="no_spbs" else "prepared"
    directory = RES/"four_gap_ablation_20261123/inputs"/f"s{seed}"/group
    reg = read(pin(evidence,REG))
    cert = read(pin(evidence,directory/"primary.json"))
    pin(evidence,directory/"assignment.json.gz",reg["inputs"][f"{seed}/{tag}"])
    pin(evidence,directory/"schedule.json",cert["schedule_sha256"])
    return cert


def from_reference(seed, evidence, record):
    directory = HUB/f"ref5_{seed}"
    clock = read(pin(evidence,directory/"timing.json"))
    cert = read(pin(evidence,directory/"B/result.json",clock["new_B_sha256"]))
    data = read(pin(evidence,directory/"B/schedule.json",cert["files"]["schedule.json"]))
    pin(evidence,directory/"B/assignment.json.gz",cert["files"]["assignment.json.gz"])
    parent = cert["parents"][0]
    a_file = Path(parent["schedule"]).parent/"primary.json"
    a = read(pin(evidence,a_file,clock["parent_A_sha256"]))["record"]
    handoff = read(pin(evidence,Path(parent["schedule"]),parent["schedule_sha256"]))
    pin(evidence,Path(parent["assignment"]),parent["assignment_sha256"])
    pin(evidence,PAPER/clock["previous_reference"],clock["previous_reference_sha256"])
    check(cert["eligible"] and cert["replay"]["valid"] and cert["target_gap"]==.01 and
          cert["record"]["gap"] <= .01+1e-9 and cert["proof"]["identically_zero_D"] and
          a["upper"] <= a["lower"]*1.01 + TOL, "Incomplete original gap certificate")
    check(abs(a["seconds"]-clock["A_seconds"])<1e-8 and
          abs(clock["total_s"]-sum(clock[k] for k in ("prep_seconds","A_seconds","B_wall_seconds")))<1e-8,
          "Reference stage clocks disagree")
    stages.audit_structure(handoff,data)
    record.update(kind="3c_full_reference", cap_s=None, charged_s=clock["total_s"], stage_A_s=a["seconds"],
                  stage_B_s=clock["B_wall_seconds"], primary_status="gap_met", secondary_status="first_1pct",
                  fixed_B_lower=cert["record"]["lower"], historical_observer_rounds=clock["calls"],
                  archived_timing_sha256=evidence[str(directory/"timing.json")])
    return data


def trace_winner(folder, method, score, evidence, cfg):
    trace = folder/("A_objectives.jsonl" if method==1 else "events.jsonl")
    events = [json.loads(line) for line in pin(evidence,trace).read_text().splitlines()]
    check(all(a["at"]<=b["at"] for a,b in zip(events,events[1:])), "Unordered native objective trace")
    minimum = min(w["a"] for w in events)
    first = next(w for w in events if w["a"]<=minimum+1e-7)
    check(abs(minimum-score["f_A"])<TOL and first["at"]<=score["used_s"], "Invalid in-budget makespan witness")
    path = pin(evidence,Path(first["path"]),first["digest"])
    cell = stages.native.quadratic.cell
    verified = cell.lift(cfg,cell.values(path),first["cycles"],rebuild=True)
    check(verified and verified[3]["valid"] and verified[4]==71940, "Native first-makespan witness failed replay")
    return verified[0],first["at"]


def control(seed, arm, evidence, record, folder, ref, cfg):
    oldarm = "scip_default" if arm=="scip" else arm
    original = OLD/f"t5_{seed}_{oldarm}"
    hashed = HUB/f"t5_{seed}_{oldarm}"
    if seed==2 and arm=="no_spbs":
        hashed = SQUARE/"s2_no_spbs"
    r = read(pin(evidence,hashed/"result.json"))
    cert = read(pin(evidence,hashed/"endpoint/primary.json"))
    data = read(pin(evidence,hashed/"endpoint/schedule.json",r["schedule_sha256"]))
    pin(evidence,hashed/"endpoint/assignment.json.gz",r["assignment_sha256"])
    check(cert["replay"]["valid"] and cert["rows"]==71940 and r["reference_s"]==ref["charged_s"] and
          r["reason"]=="time_budget" and r["f_A"]>ref["f_A"]+TOL, "Paired target or historical cap changed")
    if (hashed/"A_reuse.json").is_file():
        transfer=read(pin(evidence,hashed/"A_reuse.json"))
        pin(evidence,PAPER/transfer["source"]/"result.json",transfer["source_sha256"])
    record.update(cap_s=ref["charged_s"], historical_observer_rounds=r["calls"], fixed_B_lower=None)
    if r["stage"]=="B":
        reuse = read(pin(evidence,original/"A_reuse.json"))
        ancestor = Path(reuse["source"])
        pin(evidence,ancestor/"A_attempt1/solver.log",reuse["A_log_sha256"])
        pin(evidence,ancestor/"progress.json",reuse["source_progress_sha256"])
        state = read(pin(evidence,original/"progress.json"))
        hand = state["handoff"]
        pin(evidence,Path(hand["path"]),reuse["handoff_file"])
        check(state["hit"] is False and hand["at"]==reuse["restored_seconds"] and
              reuse["all_preceding_native_solutions_had_larger_makespan"] and
              abs(hand["a"]-r["f_A"])<TOL, "Historical first primary handoff differs")
        record.update(stage_A_s=hand["at"]-record["preparation_s"], primary_status="gap_met",secondary_status="first_1pct")
        if arm=="hem":
            supplement = folder/"hem_s3_secondary"
            report = read(pin(evidence,supplement/"result.json"))
            for p,sha in report["source_sha256"].items():
                pin(evidence,Path(p),sha)
            pin(evidence,supplement/"solver.log",report["native_log_sha256"])
            check(report["valid"] and report["handoff_sha256"]==hand["digest"] and report["primary_prefix_s"]==hand["at"] and
                  report["cap_s"]==ref["charged_s"] and report["gap_limit"]==.01, "Invalid supplemental pairing")
            check(report["status"] in ("first_1pct","time_limit") and
                  (report["status"]=="time_limit" or report["gap"]<=.01+1e-7), "Uncertified supplemental stage B")
            data = read(pin(evidence,supplement/"schedule.json.gz",report["schedule_sha256"]))
            record.update(kind="3c_stage_A_plus_new_first_gap_stage_B", fixed_B_lower=report["lower"],
                          secondary_status=report["status"],charged_s=report["charged_s"],stage_B_s=report["secondary_s"])
        else:
            log = pin(evidence,original/"B_attempt1/solver.log").read_text(encoding="utf8",errors="replace")
            statuses = re.findall(r"^SCIP Status\s*: (.*)$",log,re.M)
            check(len(statuses)==1 and "optimal" in statuses[0] and state["exhausted"] and state["search_end_s"]==r["used_s"],
                  "Extra B optimization or inaccurate local stopping time")
            dual = float(re.findall(r"^Dual Bound\s*:\s*(\S+)",log,re.M)[-1])
            check(abs(dual-r["f_B"])<TOL, "Earliest certified secondary bound differs")
            record.update(kind="3c_first_fixed_stage_B_stop",charged_s=r["used_s"],stage_B_s=r["used_s"]-hand["at"],
                          fixed_B_lower=dual)
        return data
    # The native solver ran through the paired limit in all nine Stage A timeouts.
    raw = hashed if (hashed/"A_attempt1/solver.log").is_file() else original
    if not (raw/"A_attempt1/solver.log").is_file():
        prefix=read(pin(evidence,raw/"A_reuse.json"))
        check(prefix["reference_s"]==r["used_s"] and prefix["actual_source_s"]>=prefix["reference_s"] and
              not prefix["first_hit_reused"], "No native prefix at the paired time")
        raw=Path(prefix["source"])
    state=read(pin(evidence,raw/"progress.json"))
    log=pin(evidence,raw/"A_attempt1/solver.log").read_text(encoding="utf8",errors="replace")
    nsols = int(re.findall(r"Primal Bound\s*:[^\n]*\((\d+) solutions?\)",log)[-1])
    check(state["stage"]=="A" and not state["hit"] and r["used_s"]==ref["charged_s"] and
          state["charged_s"]>=r["used_s"]-1e-7 and r["f_A"]>1.01*state["lower"]+1e-7,
          "Did not observe a native primary timeout with a gap above 1%")
    record.update(kind="3c_unique_minimum_at_limit",charged_s=r["used_s"],stage_A_s=r["used_s"]-record["preparation_s"],
                  stage_B_s=0.,primary_status="time_limit",secondary_status="no_remaining_budget",witness_s=r["witness_s"])
    if arm=="no_spbs":
        data,at=trace_winner(raw,seed,r,evidence,cfg)
        record.update(kind="3c_first_strict_primary_from_native_trace",witness_s=at)
    elif nsols==1:
        check(r["assignment_sha256"]==r["key"]["start"], "Single native solution differs from warm start")
    else:
        candidates=sorted(raw.glob("witness*.json.gz"))
        values=[stages.native.quadratic.cell.values(pin(evidence,p)) for p in candidates]
        check(nsols==len(values)+1 and sum(abs(v["Cmax"]-r["f_A"])<TOL for v in values)==1 and
              all(v["Cmax"]>=r["f_A"]-TOL for v in values), "Minimum makespan is not unique in the native pool")
    return data


def build(folder, write):
    folder = Path(folder).resolve()
    cfg,_ = stages.case_config("B6")
    hashes = {}
    for seed in (1,2,3):
        for arm in ARMS:
            cell_id=name(seed,arm)
            dest=folder/"cells"/cell_id
            evidence={}
            prep=initial(seed,arm,evidence)
            row=dict(case="B6",seed=seed,method=arm,valid=True,actual_cut_calls=None,
                     preparation_s=prep["record"]["seconds"],critical_A_lower=397.,gap_A=.01,gap_B=.01)
            if arm=="full":
                data=from_reference(seed,evidence,row)
                row["reference_sha256"]=None
            else:
                row["reference_sha256"]=hashes[name(seed,"full")]
                data=control(seed,arm,evidence,row,folder,reference,cfg)
            audit=stages.audit_schedule(data,cfg)
            check(audit["valid"] and audit["physical_checks"]>0 and
                  abs(row["charged_s"]-sum(row[k] for k in ("preparation_s","stage_A_s","stage_B_s")))<1e-6 and
                  row["charged_s"]<= (3600. if arm=="full" else reference["charged_s"])+1e-6, "Budget or replay mismatch")
            row.update(f_A=audit["f_A"], f_B=audit["f_B"],replay=audit,sources=evidence,
                       schedule_content_sha256=stages.fingerprint(data))
            if arm=="full":reference=row
            endpoint=dest/"result.json"
            sched=dest/"schedule.json.gz"
            if not sched.exists() and write:
                save(sched,data)
            check(read(sched)==data,"Historical output schedule differs")
            row["schedule_sha256"]=digest(sched)
            if not endpoint.exists() and write:
                save(endpoint,row)
            check(read(endpoint)==row,"Historical result differs from its frozen evidence")
            hashes[cell_id]=digest(endpoint)
    certificate=dict(state="complete",expected=15,validated=15,physical_replays=15,results_sha256=hashes,
                     note="14 runs use historical first stops or certified native prefixes; B6 seed 3 HEM uses a newly timed fixed Stage B.")
    path=folder/"validation.json"
    if not path.exists() and write:
        save(path,certificate)
    check(read(path)==certificate,"Historical publication certificate differs")
    return certificate


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=DEFAULT)
    parser.add_argument("--materialize",action="store_true",help="Save independently verified schedules and evidence receipts.")
    args=parser.parse_args()
    print(json.dumps(build(args.output.resolve(),args.materialize)))
