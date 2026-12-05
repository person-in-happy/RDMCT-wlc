"""Independently replay comparable endpoints and evaluate the fixed-budget success criteria."""
import argparse
import csv
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
from statistics import mean
import sys
import time

from campaign import ARMS, BUDGET, CASES, HERE, JMS, OUTPUT, SEEDS

sys.path.insert(0, str(JMS / "experiments/table2_large_20261201"))
from audit_large import audit_schedule

GATE = 3000.
TOL = 1e-4
REPLAY_TOL = 2e-4
TIME_TOL = .01
LABEL = {"full":"RL-DMCT", "no_rerank":"关闭重排", "no_spbs":"移除SPBS", "hem":"HEM", "scip":"SCIP默认"}
QUALIFIED = JMS / "results/fixed_ablation_bde_r2_20261201"


def storage(base,case):
    return OUTPUT if base == QUALIFIED and case == "E6" else base


def need(test, message):
    if not test:
        raise ValueError(message)


def unpack(raw):
    return json.loads(gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def atomic(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    part.write_bytes(raw)
    os.replace(part, path)


def csv_out(path, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    atomic(path, stream.getvalue().encode("utf-8-sig"))


def references():
    path = JMS / "results/table2_42_20261201/threshold_cells.csv"
    with path.open(encoding="utf-8-sig", newline="") as f:
        records = [r for r in csv.DictReader(f) if r["id"] in CASES and r["selected"] == "True"]
    need(len(records) == len(CASES), "Each case needs one Table 2 reference")
    return {r["id"]: r for r in records}


@lru_cache(maxsize=4)
def reference_cfg(reference_path):
    return unpack((JMS / reference_path).read_bytes())["config"]


@lru_cache(maxsize=16384)
def replay(reference_path, schedule_path, expected_sha, stored_size, modified_ns):
    raw = schedule_path.read_bytes()
    actual_sha = sha(raw)
    plain = gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw
    need(expected_sha in {actual_sha, sha(plain)}, f"Schedule hash mismatch: {schedule_path}")
    result = audit_schedule(json.loads(plain), reference_cfg(reference_path))
    need(result["valid"] and result["physical_checks"] > 0, f"Physical replay failed: {schedule_path}")
    return result


def witness(row, ref, directory):
    path = Path(row["schedule_path"])
    if not path.is_absolute():
        path = next((p / path for p in (JMS, directory) if (p/path).is_file()), JMS/path)
    stat = path.stat()
    check = replay(ref["schedule_path"], path, row["schedule_sha256"], stat.st_size, stat.st_mtime_ns)
    for metric in ("f_A","f_B"):
        need(abs(float(row[metric]) - check[metric]) <= REPLAY_TOL, f"{metric} disagrees at {path}")
    return check


def selector_evidence(folder, arm, primary):
    """Cross-check actual plugin statistics and direct decision logs for the corrected native tree."""
    if "native_statistics" not in primary:
        need(primary.get("status") in ("budget_or_global_bound","model_setup_used_budget")
             and not primary.get("calls"), f"Missing native selection evidence: {folder}")
        return {"native_primary_cut_callbacks":0}
    stats = (JMS / primary["native_statistics"]).resolve()
    need(stats.is_relative_to(folder.resolve()), f"Wrong trial supplied native statistics: {folder}")
    raw = stats.read_bytes()
    plugins = unpack(raw)["cutsel"]["plugins"]
    need("observe_cut_rounds" not in plugins, f"Selector-displacing observer present: {folder}")
    actual = plugins.get("manuscript_cutsel")
    if arm == "scip":
        need(actual is None, f"Unexpected learned policy in SCIP default: {folder}")
        calls = sum(p["calls"] for p in plugins.values())
        selected = sum(p["selected"] for p in plugins.values())
    else:
        need(actual is not None, f"Registered learned selector absent: {folder}")
        calls, selected = actual["calls"],actual["selected"]
        need(calls==primary["calls"]==primary["policy_telemetry"]["callback_calls"] and
             selected==primary["optional_selected"], f"SCIP plugin/Python callback disagreement: {folder}")
    with (stats.parent/"cut_decisions.csv").open(encoding="utf8",newline="") as f:
        events = list(csv.DictReader(f))
    trace_sha = sha("".join(r["order_sha256"] for r in events).encode())
    need(len(events)==(0 if arm=="scip" else calls) and trace_sha==primary["ordered_decisions_sha256"],
         f"Direct decisions disagree with the observed cut order: {folder}")
    return dict(native_primary_cut_callbacks=calls, native_primary_optional_selected=selected,
                native_statistics_sha256=sha(raw), native_ordered_decisions_sha256=trace_sha)


def score_cell(root, case, seed, arm, ref):
    folder = root / "cells" / f"{case}__s{seed}__{arm}"
    result_path, trace_path = folder/"result.json", folder/"trace.json"
    result, trace = unpack(result_path.read_bytes()), unpack(trace_path.read_bytes())
    need((result["case"], result["seed"], result["arm"])==(case,seed,arm), f"Cell identity: {folder}")
    need((result["budget_s"], result["stage_a_budget_s"], result["stage_b_budget_s"]) ==
         (BUDGET, GATE, BUDGET-GATE), f"Registered budgets differ: {folder}")
    need(sha(trace_path.read_bytes())==result["trace_sha256"],f"Changed trace: {folder}")
    charged = min(float(result["returned_s"]), float(BUDGET))
    need(abs(result["charged_s"]-charged) <= TOL and charged>=0.,f"Unmatched charged clock: {folder}")
    target_a, target_b = float(ref["f_A"]), float(ref["f_B"])
    lb = float(ref["primary_lower"])
    elapsed, primary_t, gap, pdi = 0., 0., 100., 0.
    hit_a = hit_both = hit_a_gate = hit_both_gate = None
    start_a = start_b = None
    previous = (math.inf, math.inf)
    hashes = []
    for index, row in enumerate(trace):
        when = float(row["at_s"])
        primary = not row["stage"].startswith("B:")
        need(elapsed-1e-5 <= when <= (GATE if primary else BUDGET)+1e-5, f"Clock outside gate: {folder}/{index}")
        elapsed = when
        check = witness(row, ref, folder)
        a,b = check["f_A"],check["f_B"]
        hashes.append(row["schedule_sha256"])
        if index == 0:
            start_a,start_b = a,b
        if primary:
            pdi += (when-primary_t)*gap
            primary_t = when
            gap = min(gap, 100.*max(0.,a-lb)/max(abs(a),abs(lb)))
        if a < previous[0]-TOL or (abs(a-previous[0]) <= TOL and b < previous[1]-TOL):
            previous = a,b
        if a <= target_a+TOL:
            if hit_a is None:
                hit_a = when
            if primary and hit_a_gate is None:
                hit_a_gate = when
            if b <= target_b+TOL:
                if hit_both is None:
                    hit_both = when
                if primary and hit_both_gate is None:
                    hit_both_gate = when
    pdi += (GATE-primary_t)*gap
    final = witness(result, ref, folder)
    for calculated,stored in ((hit_a,result["target_A_hit_s"]), (hit_both,result["target_pair_hit_s"])):
        need((calculated is None and stored is None) or
             (calculated is not None and stored is not None and abs(calculated-stored) <= TOL),
             f"First observed target time mismatch: {folder}")
    need(abs(result["global_A_lower"]-lb)<=REPLAY_TOL and abs(result["global_pdi_A_pct_s"]-pdi)<.01,
         f"Common-bound PDI mismatch: {folder}")
    need(result["schedule_sha256"] in hashes and all(abs(final[k]-v)<=REPLAY_TOL for k,v in zip(("f_A","f_B"),previous)),
         f"Delivered endpoint differs from the best verified trace endpoint: {folder}")
    primary = unpack((folder/"primary.json").read_bytes())
    corrected = root.name in ("fixed_ablation_bde_r2_20261201","fixed_cut_b3_r2_20261201") and case!="E6"
    evidence = selector_evidence(folder,arm,primary) if corrected else {}
    worker_launches = list(folder.glob("worker_attempt_*.log"))
    # NTFS creation timestamps include queue-free process startup, shared-input lock
    # waiting, endpoint replay before its receipt, and any interrupted attempts.
    actual_elapsed = result_path.stat().st_mtime - min(f.stat().st_ctime for f in worker_launches) if worker_launches else None
    return dict(case=case,seed=seed,method=arm,budget_s=BUDGET,stage_A_cutoff_s=GATE,
                charged_s=result["charged_s"],returned_s=result["returned_s"],
                external_first_launch_to_receipt_s=actual_elapsed,worker_attempts=len(worker_launches),
                primary_status=primary.get("status"),native_primary_s=primary.get("solver_seconds"),
                native_primary_PDI_pct_s=primary.get("native_pdi"),
                native_primary_cut_callbacks=evidence.get("native_primary_cut_callbacks",primary.get("calls")),
                native_primary_optional_selected=evidence.get("native_primary_optional_selected"),
                native_statistics_sha256=evidence.get("native_statistics_sha256"),
                native_ordered_decisions_sha256=evidence.get("native_ordered_decisions_sha256"),
                target_f_A=target_a,target_f_B=target_b,start_f_A=start_a,start_f_B=start_b,
                f_A=final["f_A"],f_B=final["f_B"],primary_target_s=hit_a,joint_target_s=hit_both,
                primary_hit=int(hit_a is not None),joint_hit=int(hit_both is not None),
                capped_joint_time_s=BUDGET if hit_both is None else hit_both,
                stage_A_primary_hit=int(hit_a_gate is not None),stage_A_joint_hit=int(hit_both_gate is not None),
                common_bound=lb,stage_A_common_bound_PDI_pct_s=pdi,
                physical_checks=final["physical_checks"],config_sha256=final["config_sha256"],
                schedule_path=result["schedule_path"],schedule_sha256=result["schedule_sha256"],
                trace_entries=len(hashes),trace_sha256=sha(trace_path.read_bytes()),result_sha256=sha(result_path.read_bytes()))


def strict_time_advantage(full, controls):
    # A full hit by T precedes any control that still has not hit at T.
    t = full["joint_target_s"]
    return t is not None and all(row["joint_target_s"] is None or t < row["joint_target_s"] - TIME_TOL
                                 for row in controls)


def compare(case, seed, group, time_win):
    full, controls = group["full"], [group[m] for m in ARMS if m != "full"]
    equal_a = all(abs(full["f_A"]-r["f_A"]) <= TOL for r in controls)
    times = [r["charged_s"] for r in group.values()]
    equal_time = max(times)-min(times) <= TIME_TOL
    first = all(full["f_A"] < r["f_A"]-TOL and full["f_B"] <= r["f_B"]+TOL for r in controls)
    quality = equal_a and all(full["f_B"] < r["f_B"]-TOL for r in controls)
    charged = equal_a and all(full["charged_s"] < r["charged_s"]-TIME_TOL for r in controls)
    return dict(case=case,seed=seed,first_target="Table 2 f_A and f_B on one schedule",
                primary_strict_secondary_no_worse=int(first),all_charged_times_equal=int(equal_time),
                equal_time_primary_strict_secondary_no_worse=int(equal_time and first),all_primary_equal=int(equal_a),
                tied_primary_secondary_strict=int(quality),tied_primary_faster_charged_stop=int(charged),
                tied_primary_faster_joint_target=int(equal_a and time_win),
                any_user_endpoint_criterion=int((equal_time and first) or quality or charged),
                any_common_budget_endpoint_criterion=int(first or quality or charged),
                any_including_joint_target_timing=int(first or quality or charged or (equal_a and time_win)))


def aggregate(rows):
    comparisons, summaries = [], []
    for case in CASES:
        means = {}
        for method in ARMS:
            runs = [r for r in rows if (r["case"],r["method"]) == (case,method)]
            need(len(runs)==len(SEEDS), f"Incomplete {case}/{method}")
            all_hit = all(r["joint_hit"] for r in runs)
            data = dict(case=case,method=method,replicates=len(runs),budget_s=BUDGET,
                        mean_charged_s=mean(r["charged_s"] for r in runs),
                        mean_returned_s=mean(r["returned_s"] for r in runs),
                        mean_external_first_launch_to_receipt_s=mean(r["external_first_launch_to_receipt_s"] for r in runs)
                            if all(r["external_first_launch_to_receipt_s"] is not None for r in runs) else None,
                        f_A=mean(r["f_A"] for r in runs),f_B=mean(r["f_B"] for r in runs),
                        primary_hits=sum(r["primary_hit"] for r in runs),joint_hits=sum(r["joint_hit"] for r in runs),
                        mean_joint_target_s=mean(r["joint_target_s"] for r in runs) if all_hit else None,
                        mean_capped_joint_time_s=mean(r["capped_joint_time_s"] for r in runs),
                        mean_common_bound_PDI_pct_s=mean(r["stage_A_common_bound_PDI_pct_s"] for r in runs))
            means[method] = dict(data,charged_s=data["mean_charged_s"])
            summaries.append(data)
        for seed in SEEDS:
            group={r["method"]:r for r in rows if (r["case"],r["seed"])==(case,seed)}
            controls = [group[m] for m in ARMS if m != "full"]
            comparisons.append(compare(case,seed,group,strict_time_advantage(group["full"],controls)))
        # The capped mean is a restricted mean time, identifiable at the common horizon.
        full = means["full"]
        faster = full["joint_hits"] > 0 and all(full["mean_capped_joint_time_s"] <
                   means[m]["mean_capped_joint_time_s"]-TIME_TOL for m in ARMS if m!="full")
        comparisons.append(compare(case,"mean (time restricted to 3600 s)",means,faster))
    return summaries,comparisons


def display(value):
    return format(Decimal(str(value)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP), "f")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base",type=Path,default=QUALIFIED)
    parser.add_argument("--progress",action="store_true", help="Validate completed cells and write only interim seed rows.")
    parser.add_argument("--watch",action="store_true",help="Recheck new worker waves, audit endpoints as they arrive and publish after all 45.")
    ns=parser.parse_args()
    base=ns.base.resolve()
    need(base!=OUTPUT,"The archived B6/D6 selector comparison was withdrawn. Use the qualified R2 campaign.")
    refs=references()
    out=base/"publication"
    completed = {}
    registry = b""
    expected = [(case,seed,arm) for case in CASES for seed in SEEDS for arm in ARMS]
    while True:
        if ns.watch and (base/"workers.json").is_file():
            state = (base/"workers.json").read_bytes()
            if state != registry:
                from freeze_protocol import validate
                validate()
                registry = state
        prior = len(completed)
        for case,seed,arm in expected:
            key = (case,seed,arm)
            source=storage(base,case)
            endpoint=source/"cells"/f"{case}__s{seed}__{arm}"/"result.json"
            if key in completed or ((ns.progress or ns.watch) and not endpoint.exists()):
                continue
            completed[key] = score_cell(source,case,seed,arm,refs[case])
        rows=[completed[key] for key in expected if key in completed]
        if len(rows) != prior and (ns.progress or ns.watch):
            csv_out(out/"interim_completed.csv",rows)
            print(f"Independently replayed {len(rows)}/{len(expected)} completed cells.", flush=True)
        if not ns.watch or len(rows)==len(expected):
            break
        time.sleep(30)
    if not rows:
        print("No completed cells.")
        return
    if ns.progress:
        return
    summaries, comparisons = aggregate(rows)
    csv_out(out/"by_seed.csv",rows)
    csv_out(out/"summary.csv",summaries)
    csv_out(out/"dominance.csv",comparisons)
    tex=[]
    for r in summaries:
        values=[r["case"],LABEL[r["method"]],display(r["f_A"]),display(r["f_B"]),display(r["mean_charged_s"]),
                f"{r['primary_hits']}/{r['replicates']}", f"{r['joint_hits']}/{r['replicates']}",
                display(r["mean_capped_joint_time_s"])]
        tex.append(" & ".join(values)+r"\\")
    atomic(JMS/"tables/table3_bde_fixed_ablation_rows.tex", ("\n".join(tex)+"\n").encode("utf-8"))
    checks=dict(cells=len(rows),distinct_schedules=len({r["schedule_sha256"] for r in rows}),
                source_by_case={case:storage(base,case).relative_to(JMS).as_posix() for case in CASES},
                case_seed_method_count=len({(r["case"],r["seed"],r["method"]) for r in rows}),
                trace_before_cutoff_and_digests_verified=True,full_front_first_replay=True,
                nominal_budgets_s={"preparation_plus_primary":GATE,"full":BUDGET},
                table2_source=sha((JMS/"results/table2_42_20261201/threshold_cells.csv").read_bytes()),
                reference_sha256={case:r["schedule_sha256"] for case,r in refs.items()},
                target_and_comparison_tolerance=TOL,physical_replay_tolerance=REPLAY_TOL,time_comparison_tolerance_s=TIME_TOL,
                censoring="First verified attainment of both Table 2 thresholds on one schedule; missing by 3600 s is right-censored. Mean min(T,3600) is separate from the complete observed-time mean.",
                common_pdi="0..3000 s charged preparation and makespan trace, registered common global lower bound. Before the first physically verified incumbent gap is 100%. Not a native or aggregate neighborhood-tree PDI.")
    atomic(out/"validation.json",(json.dumps(checks,indent=2,ensure_ascii=False)+"\n").encode())
    print(f"Verified {len(rows)} cells and produced {len(comparisons)} comparisons.")


if __name__=="__main__":
    main()
