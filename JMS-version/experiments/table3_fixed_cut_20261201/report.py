"""Audit fixed-budget native PDI and Table 2 common targets from completed seeds."""
import argparse
import csv
import gzip
import io
import json
import math
from pathlib import Path
import re
from statistics import mean, stdev
import sys

from campaign import ARCHIVE, JMS, METHODS, NAMES, OUTPUT, SEEDS, T, archived, check, read, save, sha, usable

sys.path.insert(0, str(JMS / "experiments/table2_large_20261201"))
from audit_large import TOL, audit_schedule
TARGET_TOL = 1e-4


def records():
    source = JMS / "results/table2_42_20261201/threshold_cells.csv"
    with source.open(encoding="utf-8-sig", newline="") as handle:
        selected = [r for r in csv.DictReader(handle) if r["selected"] == "True" and r["id"] in SEEDS]
    check(len(selected) == len(SEEDS) and {v["id"] for v in selected} == set(SEEDS), "Table 2 selection")
    targets = {}
    for row in selected:
        path = JMS / row["schedule_path"]
        data = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
        check(sha(data) == row["schedule_sha256"], "Table 2 schedule digest")
        schedule = json.loads(data)
        replay = audit_schedule(schedule, schedule["config"])
        check(all(abs(replay[n] - float(row[n])) <= TOL for n in ("f_A", "f_B")), "Table 2 target replay")
        targets[row["id"]] = row, schedule["config"]
    return source, targets


def lp_signature(run):
    packed = (run / "model.lp.gz").read_bytes()
    check(sha(packed) == read(run / "manifest.json")["lp_sha256"], str(run))
    raw = gzip.decompress(packed)
    start, body = raw.decode().replace("\r\n", "\n").split("Subject to\n")
    rows, tail = body.split("Bounds\n")
    check("Minimize\n Obj: +1 Cmax\n" in start, "Objective differs from product return")
    body_rows = re.split(r"(?m)^ [^ :]+: ", rows)[1:]
    check(len(body_rows) == read(run / "build.json")["dimensions"]["constraints"], "LP row count")
    normalized = start + "\n".join(sorted(" ".join(r.split()) for r in body_rows)) + tail
    return sha(raw), sha(normalized.encode())


def observe(run, case, seed, method, target, config):
    manifest, phase, result = [read(run / f) for f in ("manifest.json", "phase1.json", "result.json")]
    check(manifest["config"] == config == phase["config"] and manifest["method"] == method and
          manifest["seed"] == seed and manifest["time_limit"] == T and manifest["stage2_limit"] == 0 and
          manifest["cut_profile"] == "root_only" and manifest["cleaning_rule"] == "optional" and
          manifest["initialization"] == "none" and not manifest["fixed_reference"], str(run))
    check(not phase["restricted_candidate_bounds"] and phase["experiment_scope"] == "joint", str(run))
    warm_sha = manifest.get("warm_start_sha256")
    if warm_sha:
        warm = ARCHIVE / "warm" / Path(manifest["warm_start"]).name
        check(sha(warm.read_bytes()) == warm_sha and read(run / "warm_start_check.json")["accepted"], "Warm start")
    check(phase["status"] == "timelimit" and phase["primal_dual_integral"] == result["primary_primal_dual_integral"],
          "PDI endpoint mismatch")
    log = (run / "solver.log").read_text(encoding="utf-8", errors="replace")
    seconds = phase["solve_seconds"]
    nsols = phase["solutions"]
    deadline = re.search(r"Solving Time \(sec\)\s*:\s*([\d.]+)", log)
    primal = re.search(r"Primal Bound\s*:\s*([-+.e\d]+) \((\d+) solutions?\)", log)
    check(deadline and abs(float(deadline[1])-seconds) <= .006 and seconds >= T-.05, "SCIP log timing")
    check(primal and int(primal[2]) == nsols, "SCIP log solution count")
    first, second = float(target["f_A"]), float(target["f_B"])
    if nsols:
        replay = audit_schedule(phase, config)
        f_a, f_b = replay["f_A"], replay["f_B"]
        check(phase["original_model_check"] and abs(f_a-float(primal[1])) <= TOL, "SCIP vs. physical objective")
    else:
        check(not phase["events"] and not result["result_eligible"], "Missing incumbent")
        f_a = f_b = None
    callback = {}
    if method != "scip":
        callback = read(run / "cutsel_telemetry.json")
        check(callback["nonroot_calls"] == 0 and callback["root_calls"] == callback["callback_calls"], "Root only")
    raw_sha, normalized_sha = lp_signature(run)
    pdi = phase["primal_dual_integral"]
    check(math.isfinite(pdi) and 0 <= pdi <= 100*seconds + .001, "Invalid native PDI")
    first_bound_time = last_bound_before_cutoff = plateau_pdi = None
    if nsols and f_a and phase["dual_bound"] > 0:
        progress = [line.split("|") for line in log.splitlines() if "|" in line]
        finite = [line for line in progress if len(line) > 15 and
                  re.fullmatch(r"\s*[+\d.]+s", line[0]) and
                  re.fullmatch(r"\s*[+-]?[\d.]+e[+-]\d+\s*", line[14], flags=re.I) and
                  re.fullmatch(r"\s*[+-]?[\d.]+e[+-]\d+\s*", line[15], flags=re.I)]
        if finite and all(abs(float(r[14])-phase["dual_bound"]) < TOL and
                          abs(float(r[15])-f_a) < TOL for r in finite):
            first_bound_time = float(finite[0][0].strip().rstrip("s"))
            times = [float(r[0].strip().rstrip("s")) for r in finite]
            before_cutoff = [t for t in times if t <= T]
            if before_cutoff:
                last_bound_before_cutoff = max(before_cutoff)
            gap = 100*(1-phase["dual_bound"]/phase["cmax"])
            plateau_pdi = 100*first_bound_time+gap*(seconds-first_bound_time)
    cutoff_pdi = pdi
    tail_gap = None
    proof = "SCIP returned at the fixed cutoff"
    if seconds > T:
        check(not re.search(r"\brestart(?:ing|ed|s)?\b", log, flags=re.I)
              and log.lower().count("presolving:") == 1, "Unverified restart history at fixed deadline")
        if not nsols:
            check(abs(pdi-100*seconds) <= 1e-6, "Unexplained PDI without an incumbent")
            tail_gap = 100.
            proof = "No incumbent by solver return. PDI stayed at 100%."
        else:
            check(last_bound_before_cutoff is not None and plateau_pdi is not None and
                  abs(pdi-plateau_pdi) <= 1e-6 and warm_sha and nsols == 1,
                  "Cannot reconstruct bounds and incumbent at deadline")
            warm_values = read(ARCHIVE / "warm" / Path(manifest["warm_start"]).name)["values"]
            check(warm_values == read(run / "variables_phase1.json")["values"],
                  "Endpoint differs from original, pre-deadline incumbent")
            tail_gap = 100*(1-phase["dual_bound"]/phase["cmax"])
            proof = ("One tree, unmodified accepted warm start, identical finite bounds before and after "
                     "deadline; independently reconstructed plateau area matches native PDI.")
        cutoff_pdi -= (seconds-T)*tail_gap
    return dict(instance=case, solver_seed=seed, selector=NAMES[method], budget_s=T, solving_s=seconds,
                target_f_A=first, target_f_B=second, actual_f_A=f_a, actual_f_B=f_b,
                has_incumbent=int(bool(nsols)), f_A_hit=int(bool(nsols) and f_a <= first+TARGET_TOL),
                joint_hit=int(bool(nsols) and f_a <= first+TARGET_TOL and f_b <= second+TARGET_TOL),
                pdi_pct_s=cutoff_pdi, native_pdi_at_return_pct_s=pdi, overrun_s=seconds-T,
                overrun_gap_pct=tail_gap, cutoff_proof=proof,
                final_dual_bound=phase["dual_bound"], first_logged_bound_s=first_bound_time,
                last_equal_bounds_log_at_or_before_300s=last_bound_before_cutoff,
                pdi_if_bounds_stay_at_first_log=plateau_pdi, root_callbacks=callback.get("root_calls"),
                mean_input_cuts=callback.get("mean_input_cuts"), forced_cuts=callback.get("total_forced_cuts"),
                selected_optional_cuts=callback.get("selected_feature_summary", {}).get("selected_count", 0) if callback else None,
                warm_sha256=warm_sha, weight_sha256=(manifest["policy"] or {}).get("sha256"),
                lp_sha256=raw_sha, unordered_lp_sha256=normalized_sha, target_schedule_sha256=target["schedule_sha256"],
                source=run.relative_to(JMS).as_posix(), phase1_sha256=sha((run / "phase1.json").read_bytes()),
                solver_log_sha256=sha((run / "solver.log").read_bytes()))


def write_csv(path, rows):
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, rows[0].keys())
    writer.writeheader()
    writer.writerows(rows)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(buf.getvalue(), encoding="utf-8-sig", newline="")
    tmp.replace(path)


def publish(historical=False):
    source, targets = records()
    out = OUTPUT / "historical_row_order_audit" if historical else OUTPUT
    out.mkdir(parents=True, exist_ok=True)
    rows, summary = [], []
    for case, (target, config) in targets.items():
        per_case = []
        for method in METHODS:
            group = []
            for seed in (1, 2, 3):
                run = archived(case, seed, method) if historical else usable(case, seed, method)
                check(run, f"Missing verified run: {case}/{seed}/{method}")
                group.append(observe(run, case, seed, method, target, config))
            pdis = [r["pdi_pct_s"] for r in group]
            summary.append(dict(instance=case, selector=NAMES[method], repeats=len(group), budget_s=T,
                                mean_pdi_pct_s=mean(pdis), sample_sd_pdi_pct_s=stdev(pdis),
                                objective_A_hits=sum(r["f_A_hit"] for r in group),
                                joint_hits=sum(r["joint_hit"] for r in group), incumbent_runs=sum(r["has_incumbent"] for r in group),
                                target_f_A=float(target["f_A"]), target_f_B=float(target["f_B"])))
            per_case.extend(group)
        check(len({r["unordered_lp_sha256"] for r in per_case}) == 1, "Different mathematical models")
        check(len({r["warm_sha256"] for r in per_case}) == 1, "Different starts")
        if not historical:
            for seed in (1, 2, 3):
                check(len({r["lp_sha256"] for r in per_case if r["solver_seed"] == seed}) == 1, "Different ordered LPs")
        rows.extend(per_case)
    write_csv(out / "by_seed.csv", rows)
    write_csv(out / "summary.csv", summary)
    overruns = [{k: r[k] for k in ("instance","selector","solver_seed","solving_s","overrun_s",
                 "native_pdi_at_return_pct_s","pdi_pct_s","first_logged_bound_s","last_equal_bounds_log_at_or_before_300s",
                 "overrun_gap_pct","final_dual_bound","actual_f_A","actual_f_B","cutoff_proof")} for r in rows if r["overrun_s"] > 0]
    save(out / "validation.json", dict(results=18, table2_reference=source.relative_to(JMS).as_posix(),
         reference_sha256=sha(source.read_bytes()), all_objectives_replayed=True, native_pdi_log_time_checked=True,
         lp_order_required=not historical, physical_replay_tolerance=TOL, target_tolerance=TARGET_TOL, all_seeds_counted=True,
         solver_overruns=overruns,
         definitions=dict(PDI="SCIP getPrimalDualIntegral() in percent seconds. Lower is better. Report the area through 300 s. For a delayed return, subtract the verified constant-gap tail after 300 s, retaining the original endpoint value. Finite nonzero same-sign bounds use 100*abs(U-L)/max(abs(U),abs(L)); a missing incumbent uses 100%. Include runs without an incumbent in the mean.",
              PDI_source="https://scipopt.org/doc-10.0.1/html/stat_8c_source.php",
              budget="SCIP optimization including presolve, root cut selection, and branching. Model construction, policy loading, and validation/loading of the shared existing B6 start occur outside this budget.",
              target="Componentwise attainment against the audited selected (f_A, f_B) of Table 2 for this instance. For Phase A, a hit means the final physical f_A is at most the common target plus tolerance. Joint hits require both inequalities on the same returned schedule.",
              missing="No incumbent counts as a miss for both rates. All three solver seeds (1, 2, 3) enter each PDI mean and hit-rate denominator.",
              initialization="B3 cold and B6 shared, revalidated warm start. Root only, at most one separation round; one SCIP thread, training seed 1 for both learned selectors.")))
    for r in summary:
        print(r["instance"], r["selector"], f'{r["mean_pdi_pct_s"]:.2f}', f'{r["objective_A_hits"]}/3', f'{r["joint_hits"]}/3')


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--historical", action="store_true", help="Audit the original 18 runs without matching LP row order.")
    publish(parser.parse_args().historical)
