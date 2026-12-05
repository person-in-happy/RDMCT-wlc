"""Publish the paired, common-clock B3/B6 cut comparison after all 18 trials."""
import argparse
import csv
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
from statistics import mean, stdev
from types import SimpleNamespace
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
BASES = {"B3": JMS / "results/fixed_cut_b3_r2_20261201", "B6": JMS / "results/fixed_ablation_bde_r2_20261201"}
OUTPUT = JMS / "results/fixed_cut_b3_b6_r2_20261201"
REF = JMS / "results/table2_42_20261201/threshold_cells.csv"
ARMS = {"scip": "SCIP默认", "hem": "HEM", "full": "RL-DMCT-S"}
SEEDS = (1, 2, 3)
GATE, LIMIT, EPS = 3000., 3600., 1e-4

from publish import atomic, csv_out, need, score_cell, unpack


def read(path):
    return unpack(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, data):
    atomic(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode())


def references():
    with REF.open(encoding="utf-8-sig", newline="") as f:
        out = {r["id"]: r for r in csv.DictReader(f) if r["id"] in BASES and r["selected"] == "True"}
    need(set(out) == set(BASES), "B3 and B6 must have frozen Table 2 targets")
    return out


def input_dir(case, seed):
    if case == "B6":
        return JMS / "results/four_gap_ablation_20261123/inputs" / f"s{seed}"
    return BASES[case] / "inputs" / f"s{seed}"


def matrix_identity(case, seed, out, ref):
    """Rebuild each method's writer input. The solver job did not export its LP bytes."""
    from b3_inputs import get_input
    from native_primary import b6_input, capacity, native, policy, strengthen
    from trial import metrics
    src = input_dir(case, seed)
    cfg = native.Config(**read(JMS / ref["schedule_path"])["config"])
    ctx = SimpleNamespace(case=case, seed=seed, cfg=cfg, base=BASES[case])
    loader = get_input if case == "B3" else b6_input
    raw, _, _, _ = loader(ctx, False)
    warm, values, _, _ = loader(ctx, True)
    cap = math.ceil(metrics(raw)["cmax"] - 1e-7)
    dims = capacity(cfg, cap)
    restricted = replace(cfg, max_pairs=dims["pairs"], max_cycles=dims["cycles"])
    arms = {}
    for arm in ARMS:
        x = native.model.Integrated(restricted)
        m = x.model
        try:
            native.quadratic.cell.scip_settings(m, dict(n=ref["n"], seed=seed, seconds=GATE, gap=0.), out)
            m.setRealParam("limits/memory", 1800.)
            m.setRealParam("numerics/feastol", 1e-6)
            strengthen(x, dims, raw, cap)
            m.addCons(x.cmax >= float(ref["primary_lower"])-1e-7, name="published_global_lower")
            m.setObjective(x.cmax, "minimize")
            solution = native.quadratic.cell.attach(x, values)
            need(m.addSol(solution), "SCIP rejected the independently replayed warm start")
            agent, weights = policy(m, arm, seed)
            with tempfile.NamedTemporaryFile(delete=False, dir=out, suffix=".lp") as tmp:
                path = Path(tmp.name)
            try:
                m.writeProblem(str(path), verbose=False)
                arms[arm] = dict(lp_sha256=digest(path), device=weights["device"], policy=weights,
                                 threads=m.getParam("parallel/maxnthreads"), lp_threads=m.getParam("lp/threads"),
                                 clocktype=m.getParam("timing/clocktype"),
                                 root_separation_rounds=m.getParam("separating/maxroundsroot"),
                                 tree_separation_rounds=m.getParam("separating/maxrounds"),
                                 presolve_rounds=m.getParam("presolving/maxrounds"),
                                 base_rows=x.original_dimensions["constraints"], base_variables=x.original_dimensions["variables"])
            finally:
                path.unlink(missing_ok=True)
        finally:
            m.freeProb()
    need(len({a["lp_sha256"] for a in arms.values()}) == 1, f"Reconstructed inputs differ: {case}/{seed}")
    need(all(a["device"] == "CPU" and a["threads"] == a["lp_threads"] == 1 for a in arms.values()), "CPU mismatch")
    fn = "schedule.json" if case == "B6" else "schedule.json.gz"
    return dict(seed=seed, case=case, preparations={key: {
        "schedule_sha256": digest(src / key / fn), "assignment_sha256": digest(src / key / "assignment.json.gz"),
        "f_A":metrics(witness)["cmax"],"f_B":metrics(witness)["secondary"]}
        for key,witness in (("raw",raw),("prepared",warm))}, arms=arms, cap=cap, domain=dims)


def inspect_matrices():
    need(os.environ.get("PYTHONHASHSEED") == "0", "Reconstruct matrices with PYTHONHASHSEED=0 as in the campaign")
    out = OUTPUT / "matrix_reconstruction"
    out.mkdir(parents=True, exist_ok=True)
    refs = references()
    for case, ref in refs.items():
        for seed in SEEDS:
            print(f"Checking {case}, seed {seed}, three primary models", flush=True)
            folder = out/f"{case}_s{seed}"
            folder.mkdir(exist_ok=True)
            proof = matrix_identity(case, seed, folder, ref)
            proof["builder_sha256"] = digest(HERE / "native_primary.py")
            proof["verified_builder_sha256"] = digest(HERE / "verified_primary.py")
            proof["launcher_sha256"] = digest(HERE / "campaign.py")
            write_json(folder/"matrix.json", proof)


def summary_row(case, arm, group):
    def complete_mean(field):
        values = [r[field] for r in group]
        return mean(values) if all(v is not None for v in values) else None

    return dict(instance=case, selector=ARMS[arm], seeds=len(group), stage_A_clock_s=GATE,total_clock_s=LIMIT,
                mean_common_bound_pdi=mean(r["common_bound_pdi"] for r in group),
                sd_common_bound_pdi=stdev(r["common_bound_pdi"] for r in group),
                native_pdi_runs=sum(r["native_scip_pdi"] is not None for r in group),
                native_time_runs=sum(r["native_scip_s"] is not None for r in group),
                mean_native_scip_pdi=complete_mean("native_scip_pdi"),
                mean_native_scip_s=complete_mean("native_scip_s"),
                native_runs_multiple_attempts=sum(r["native_solver_attempts"] > 1 for r in group),
                native_measure_scope="Mean over three seeds; both native measures use the last reported primary SCIP call per seed. A missing seed leaves that mean unreported.",
                primary_hits=sum(r["primary_A_gate_hit"] for r in group),
                endpoint_joint_hits=sum(r["final_joint_hit"] for r in group),
                any_verified_joint_hits=sum(r["any_verified_joint_hit"] for r in group),
                actual_cut_callbacks=sum(r["selector_calls"] for r in group),
                final_mean_f_A=mean(r["final_f_A"] for r in group),
                final_mean_f_B=mean(r["final_f_B"] for r in group))


def dispatch(native, arm, folder):
    need(native.get("native_statistics"),f"No native selector statistics in {folder}")
    path = JMS / native["native_statistics"]
    need(path.parent.parent == folder and path.is_file(),"Unexpected selector statistics path")
    plugins = read(path)["cutsel"]["plugins"]
    need(digest(path)==native["native_statistics_sha256"] and plugins==native["cutsel_plugins"],
         "Raw SCIP cut-selector statistics changed")
    need("observe_cut_rounds" not in plugins,"Censoring cut-selection plugin detected")
    if arm == "scip":
        need("manuscript_cutsel" not in plugins,"Default baseline contains a learned plugin")
        measured = sum(r["calls"] for r in plugins.values())
        selected = sum(r["selected"] for r in plugins.values())
        ledger = None
        direct = None
        fallback = None
    else:
        actual = plugins["manuscript_cutsel"]
        ledger = path.parent / "cut_decisions.csv"
        need(JMS/native["cut_decisions"]==ledger and digest(ledger)==native["cut_decisions_sha256"],"Changed decision ledger")
        with ledger.open(encoding="utf-8",newline="") as f:
            decisions=list(csv.DictReader(f))
        measured = actual["calls"]
        selected = actual["selected"]
        direct = native["policy_telemetry"]["callback_calls"]
        fallback = int(native["fallback_calls"])
        need(measured==direct==len(decisions)==native["calls"],"SCIP/plugin/decision dispatch counts disagree")
        need(0 <= fallback < sum(int(d["offered"])>1 and int(d["selected"])>0 for d in decisions),
             "No verified successful learned choice among multiple candidates")
        need(sum(int(row["selected"]) for row in decisions)==selected,"SCIP selected-cuts total disagrees")
        need(hashlib.sha256("".join(row["order_sha256"] for row in decisions).encode()).hexdigest()
             == native["ordered_decisions_sha256"],"Actual selected order hash mismatch")
    need(measured==native["calls"] and selected==native["optional_selected"],"Worker/native dispatch counts differ")
    need(measured>0 and selected>0,f"Cannot attribute {folder.name} to a selector without actual decisions")
    return dict(selector_calls=measured,selector_optional_selected=selected,policy_direct_calls=direct,
                policy_fallback_calls=fallback,
                actual_statistics_sha256=digest(path),decision_ledger_sha256=digest(ledger) if ledger else None)


def seed_row(case, seed, arm, ref, matrix):
    base = BASES[case]
    folder = base / "cells" / f"{case}__s{seed}__{arm}"
    result, native, trace = [read(folder/f) for f in ("result.json","primary.json","trace.json")]
    scored = score_cell(base, case, seed, arm, ref)
    need(result["stage_a_budget_s"] == GATE and result["budget_s"] == LIMIT, "Not a formal budget cell")
    need(result["trace_sha256"] == digest(folder/"trace.json"), "Published trace checksum changed")
    need(abs(scored["stage_A_common_bound_PDI_pct_s"]-result["global_pdi_A_pct_s"]) < 1e-3,
         f"Trajectory integral differs from the executed worker for {case}/{seed}/{arm}")
    expected = matrix["arms"][arm]
    need(digest(HERE/"verified_primary.py")==matrix["verified_builder_sha256"],"Verified production builder changed")
    actual_lp=JMS/native["native_lp"]
    need(actual_lp.parent.parent==folder and digest(actual_lp)==expected["lp_sha256"]==native["native_lp_sha256"],
         "Executed and independently reconstructed LP bytes differ")
    need(matrix["cap"] == math.ceil(native["raw_cmax"]-1e-7) and matrix["domain"] == native["domain"],
         "Reconstructed model differs from measured sizes/cap")
    primary = [r for r in trace if not r["stage"].startswith("B:")]
    raw = primary[0]
    prepared = next((r for r in primary if r["stage"] == "A:SPBS"), raw)
    for role, observed in (("raw",raw),("prepared",prepared)):
        name = "schedule.json" if case == "B6" else "schedule.json.gz"
        source = input_dir(case,seed) / role / name
        need(digest(source) == matrix["preparations"][role]["schedule_sha256"]
             and read(JMS/observed["schedule_path"]) == read(source),
             f"Decoded {role} schedule differs from the frozen matrix-audit input")
        for key in ("f_A", "f_B"):
            need(abs(observed[key] - matrix["preparations"][role][key]) <= 2e-4, f"{role} input differs")
    nativetime = native.get("solver_seconds")
    if nativetime is not None:
        need(math.isfinite(nativetime) and nativetime >= 0., "Invalid native solve time")
    native_pdi = native.get("native_pdi")
    if native_pdi is not None:
        need(math.isfinite(native_pdi) and native_pdi >= -1e-4, "Invalid native PDI")
        if nativetime is not None:
            need(native_pdi <= 100*nativetime+.01, "SCIP PDI outside its native time range")
    if native_pdi is not None or nativetime is not None:
        need(native["model_rows"] == expected["base_rows"] and native["variables"] == expected["base_variables"], "Base problem size differs")
        need(native["policy"] == expected["policy"], "Policy configuration differs from the validated model")
    # The A-stage incumbent callback verifies physical outcomes. The B endpoint
    # can use a different schedule, so both rates get separate flags.
    end_joint = scored["f_A"] <= scored["target_f_A"]+EPS and scored["f_B"] <= scored["target_f_B"]+EPS
    logs = sorted(folder.glob("primary_*/solver.log"))
    attempts = sorted(folder.glob("worker_attempt_*.log"))
    learn_calls = sum(len(re.findall(rb"len cuts:\s*\d+", f.read_bytes())) for f in attempts) if arm!="scip" else None
    return dict(instance=case, solver_seed=seed, selector=ARMS[arm], arm=arm,
                stage_A_clock_s=GATE,total_clock_s=LIMIT,global_A_lower=scored["common_bound"],
                common_bound_pdi=scored["stage_A_common_bound_PDI_pct_s"], native_scip_pdi=native_pdi,native_scip_s=nativetime,
                native_status=native["status"],native_upper=native.get("native_upper"),native_lower=native.get("global_dual"),
                native_solver_attempts=len(logs),native_pdi_scope="last returned SCIP optimize() call; excludes initial preparation, model build and later stages",
                target_f_A=scored["target_f_A"],target_f_B=scored["target_f_B"],primary_A_gate_hit=scored["stage_A_primary_hit"],
                primary_A_hit_s=next((r["at_s"] for r in primary if r["f_A"] <= scored["target_f_A"]+EPS),None),
                stage_A_terminal_f_A=primary[-1]["f_A"],stage_A_terminal_f_B=primary[-1]["f_B"],
                final_f_A=scored["f_A"],final_f_B=scored["f_B"],final_joint_hit=int(end_joint),
                any_verified_joint_hit=scored["joint_hit"],first_verified_joint_s=scored["joint_target_s"],
                **dispatch(native, arm, folder),learned_calls_worker_logs=learn_calls,
                raw_schedule_sha256=matrix["preparations"]["raw"]["schedule_sha256"],
                start_schedule_sha256=matrix["preparations"]["prepared"]["schedule_sha256"],
                start_assignment_sha256=matrix["preparations"]["prepared"]["assignment_sha256"],
                reconstructed_lp_sha256=expected["lp_sha256"],actual_lp_sha256=native["native_lp_sha256"],
                frozen_policy_sha256=expected["policy"].get("checkpoint_sha256"),
                solver_threads=expected["threads"],device=expected["device"],
                result_path=(folder/"result.json").relative_to(JMS).as_posix(),result_sha256=digest(folder/"result.json"),
                native_sha256=digest(folder/"primary.json"),native_logs_sha256="|".join(digest(f) for f in logs),
                schedule_path=scored["schedule_path"], schedule_sha256=scored["schedule_sha256"],
                trace_sha256=scored["trace_sha256"],physical_checks=scored["physical_checks"])


def number(x):
    if x is None:
        return "--"
    return format(Decimal(str(x)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP), "f")


def tex(path, rows):
    atomic(path, ("".join(" & ".join(r)+r"\\"+"\n" for r in rows)).encode("utf-8"))


def publish():
    refs = references()
    rows, summaries = [], []
    for case,ref in refs.items():
        for seed in SEEDS:
            matrix_path = OUTPUT / "matrix_reconstruction" / f"{case}_s{seed}" / "matrix.json"
            matrix = read(matrix_path)
            need(len({v["lp_sha256"] for v in matrix["arms"].values()})==1, "Different LP inputs")
            paired = [seed_row(case, seed, arm, ref, matrix) for arm in ARMS]
            need(all(len({r[k] for r in paired}) == 1 for k in
                 ("start_schedule_sha256","start_assignment_sha256","reconstructed_lp_sha256","device","solver_threads")),
                 "Within-pair input mismatch")
            rows.extend(paired)
        for arm in ARMS:
            group = [r for r in rows if (r["instance"],r["arm"]) == (case,arm)]
            summaries.append(summary_row(case,arm,group))
    csv_out(OUTPUT/"by_seed.csv", rows)
    csv_out(OUTPUT/"summary.csv",summaries)
    tex(JMS/"tables/table3_b3_b6_rerun_rows.tex", [[r["instance"],r["selector"],number(r["mean_common_bound_pdi"]),
        number(r["mean_native_scip_pdi"]),number(r["mean_native_scip_s"]),
        f"{r['primary_hits']}/3", f"{r['endpoint_joint_hits']}/3"] for r in summaries])
    tex(JMS/"tables/table3_cut_seed_rerun_rows.tex", [[case,str(seed),*[number(next(r["common_bound_pdi"] for r in rows
        if (r["instance"],r["solver_seed"],r["arm"])==(case,seed,arm))) for arm in ARMS]]
        for case in refs for seed in SEEDS])
    write_json(OUTPUT/"validation.json", dict(runs=len(rows),paired_groups=6,table2_ref_sha256=digest(REF),
        clock="Stage A includes preparation, model assembly, validation and search until 3000 s; final delivery deadline 3600 s.",
        common_pdi="Integral of 100*(U-L)/max(abs(U),abs(L)) for physically verified incumbent U and the same certified global L per case. 100 until the first verified schedule.",
        native_pdi="Native PDI and time are SCIP getPrimalDualIntegral() and getSolvingTime() from the last recorded primary solve per seed, excluding preparation and model setup. Table 3(a) reports the three-seed arithmetic means; an incompletely observed mean is marked --. Native invocation logs and attempt counts are retained in by_seed.csv.",
        joint="Each final schedule must satisfy both Table 2 values within 1e-4. The published primary rate requires a verified f_A hit in stage A.",
        lp="Each formal worker archived native_original.lp before solving. Its SHA-256 must agree with the paired methods and the independent per-method rebuild from the same seed inputs, frozen selector, and PYTHONHASHSEED=0.",
        callbacks="Only original SCIP native selector statistics are accepted. For learned selectors, the selected-cut total, direct method telemetry, per-decision ledger and order hash must agree. The previously installed high-priority counter invalidates a trial.",
        all_endpoint_and_improving_trace_events_physically_replayed=True, cutoff_tolerance=EPS,
        summary_sha256=digest(OUTPUT/"summary.csv"),rows_sha256=digest(OUTPUT/"by_seed.csv")))


def watch():
    from campaign import locked

    OUTPUT.mkdir(parents=True,exist_ok=True)
    with locked(OUTPUT/"cut_audit.lock"):
        refs=references()
        audited={}
        failures={}
        begun=time.time()
        while True:
            for case,base in BASES.items():
                for seed in SEEDS:
                    matrix=read(OUTPUT/"matrix_reconstruction"/f"{case}_s{seed}"/"matrix.json")
                    for arm in ARMS:
                        key=f"{case}__s{seed}__{arm}"
                        result=base/"cells"/key/"result.json"
                        if not result.exists():
                            continue
                        signature=digest(result)
                        if key in audited and audited[key]["result_sha256"]==signature:
                            continue
                        try:
                            audited[key]=seed_row(case,seed,arm,refs[case],matrix)
                            failures.pop(key,None)
                        except (ValueError,KeyError,AssertionError,FileNotFoundError) as exc:
                            audited.pop(key,None)
                            failures[key]=dict(result_sha256=signature,error=str(exc))
            eta=[]
            for base in BASES.values():
                status=base/"status.json"
                if status.is_file():
                    eta.append(read(status).get("remaining_s") or 0.)
            rem=max(eta) if eta else None
            elapsed=time.time()-begun
            data=dict(verified=len(audited),expected=18,failures=failures,by_seed=audited,elapsed_s=elapsed,
                      estimated_remaining_s=rem,estimated_total_s=rem+elapsed if rem is not None else None,
                      estimate_basis="Latest conservative full-campaign upper time estimate; other BDE cases can finish later than the B6 subset.",
                      updated_epoch_s=time.time())
            write_json(OUTPUT/"live_cut_audit.json",data)
            print(f"{len(audited)}/18 passed, {len(failures)} failed; elapsed {elapsed/3600:.2f} h, "
                  f"estimated total/remaining {data['estimated_total_s']}/{rem} s",flush=True)
            if len(audited)==18:
                return
            time.sleep(30.)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions=parser.add_mutually_exclusive_group()
    actions.add_argument("--prepare-models", action="store_true")
    actions.add_argument("--watch-verified", action="store_true",help="Audit incoming endpoints without editing any manuscript tables")
    args = parser.parse_args()
    if args.prepare_models:
        inspect_matrices()
    elif args.watch_verified:
        watch()
    else:
        publish()
