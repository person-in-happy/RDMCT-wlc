"""Audit the six four-wafer endpoints and recompute the two Table 4 columns."""
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from statistics import mean
import sys

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
FROZEN = JMS / "results" / "table4_spbs_300s_20261129"
sys.path[:0] = [str(HERE.parent / "table4_comparators_20261127"),
                str(HERE.parent / "lex_campaign_20261127")]
from native_audit import NativeSession, verify_cell
from campaign_audit import audit_schedule, read

CASE = "n4_h3"
SEEDS = (1, 2, 3)
TARGET_TOL = 1.001e-6
TIME_TOL = 1e-6


def require(condition, message):
    if not condition:
        raise ValueError(message)


def close(first, second, tolerance, message):
    require(math.isclose(first, second, rel_tol=0, abs_tol=tolerance), message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_hash(path, expected):
    require(digest(path) == expected, f"Digest mismatch at {path}")


def write_csv(path, records):
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    tmp.replace(path)


def check_full(out, seed, ref, spec):
    folder = out / "references" / f"{CASE}__s{seed}" / CASE
    state_file = folder / "case.json"
    check_hash(state_file, ref["case_sha256"])
    check_hash(folder.parent / "manifest.json", ref["manifest_sha256"])
    manifest = read(folder.parent / "manifest.json")
    check_hash(folder / "spec.json", manifest["spec_sha256"])
    state = read(state_file)
    require(state["state"] == "completed" and state["active"] is None, "Incomplete full run")
    require(state["stages"] == ref["stage_summary"] and "A" in state["stages"], "Stage ledger mismatch")
    require(ref["start_schedule"] == spec["start_schedule"] and
            ref["initial_certificate"] == spec["initial_certificate"], "Full initialization differs")
    require(ref["input_sha256"] == spec["input_sha256"] and ref["preparation_seconds"] == spec["preparation_seconds"],
            "Full run changed the seed input or preparation charge")
    require(ref["gap_A"] == .0001 and ref["gap_B"] == .01 and
            ref["stall_nodes"] == 100 and ref["patience_seconds"] == 300, "Unexpected full stopping rule")
    close(sum(v["elapsed_seconds"] for v in state["stages"].values()), ref["T_R"], .01, "Stage times differ")
    close(state["elapsed_seconds"], ref["T_R"], TIME_TOL, "Full clock mismatch")
    close(ref["f_A"], ref["fA_R"], 0, "Inconsistent target")
    require(0 < ref["T_R"] <= ref["registered_total_budget_seconds"] + .01 and
            spec["preparation_seconds"] <= ref["T_R"], "Invalid full runtime")
    endpoint = folder / state["final_endpoint"]
    require(endpoint.resolve() == Path(ref["endpoint"]).resolve(), "Final pointer mismatch")
    check_hash(endpoint, ref["endpoint_sha256"])
    evidence = read(endpoint)
    for name, value in evidence["hashes"].items():
        check_hash(endpoint.parent / name, value)
    require(evidence["hashes"].get("assignment.json.gz") == ref["assignment_sha256"], "Full assignment mismatch")
    require(evidence["hashes"]["schedule.json.gz"] == ref["schedule_sha256"], "Full schedule mismatch")
    require(ref["f_A"] <= state["primary_cap"] + TARGET_TOL, "Secondary stage lost protected primary bound")
    return " | ".join(f"{stage}={entry['stop_reason']}" for stage, entry in state["stages"].items())


def check_control(folder, rec, ref_file, ref, spec):
    check_hash(ref_file, rec["reference_sha256"])
    check_hash(HERE / "fa_target.py", rec["program_sha256"])
    for name, expected in rec["native_program_sha256"].items():
        check_hash(HERE.parent / name, expected)
    close(rec["reference_fA"], ref["fA_R"], 0, "Control used another target")
    close(rec["limit_s"], ref["T_R"], 0, "Control used another time budget")
    close(rec["common_preparation_s"], spec["preparation_seconds"], TIME_TOL, "Preparation time mismatch")
    require(rec["source_sha256"] == spec["input_sha256"], "Comparator changed the start")
    require(spec["preparation_seconds"] - TIME_TOL <= rec["charged_s"] <= ref["T_R"] + TIME_TOL,
            "Charged control time outside its budget")
    pointer = read(folder / "latest.json")
    witness = pointer["record"]
    close(witness["target_tolerance"], TARGET_TOL, 1e-15, "Unregistered target tolerance")
    close(witness["reference_fA"], ref["fA_R"], 0, "First-hit monitor target mismatch")
    close(witness["time_limit_seconds"], ref["T_R"], 0, "Monitor budget mismatch")
    for reported, key in (("f_A", "cmax"), ("f_B", "secondary")):
        close(witness["metrics"][key], rec[reported], TARGET_TOL, "Persisted incumbent differs")
    input_schedule = JMS / spec["start_schedule"]
    candidate = folder / pointer["data"] if pointer["data"] else input_schedule
    require(read(candidate) == read(JMS / rec["schedule"]), "Published schedule differs from checkpoint")
    rows = rec["native_validation"]
    require(rows and rows["valid"] and rows["checked_original_rows"] > 0, "Missing in-run native attestation")
    require(witness["native_validation"] == rows, "Changed first-hit native attestation")
    already_met = spec["start_score"]["cmax"] <= ref["fA_R"] + TARGET_TOL
    require((rec["stop"] == "initial_hit") == already_met, "First available input target was missed")
    achieved = rec["f_A"] <= ref["fA_R"] + TARGET_TOL
    require(witness["target_hit"] == achieved, "First-hit monitor conflicts with endpoint")
    if achieved:
        require(rec["stop"] in ("initial_hit", "target_hit") and
                witness["hit_source"] == rec["hit_source"], "Inconsistent first-hit receipt")
        close(rec["hit_time_seconds"], witness["hit_time_seconds"], TIME_TOL, "First-hit time mismatch")
        close(rec["charged_s"], witness["hit_time_seconds"], TIME_TOL, "Did not stop charging at first hit")
        if already_met:
            require(not pointer["data"] and rec["schedule_sha256"] == spec["input_sha256"],
                    "Initial-hit schedule is not the validated starting schedule")
            close(rec["charged_s"], spec["preparation_seconds"], TIME_TOL, "Initial availability time differs")
    else:
        require(rec["stop"] == "paired_wall_limit" and rec["hit_time_seconds"] is None and
                witness["hit_time_seconds"] is None, "Time-limited result carries a hit")
        close(rec["charged_s"], ref["T_R"], TIME_TOL, "Non-hitting control stopped prematurely")
    return rec["stop"]


def run(out):
    rows = []
    for seed in SEEDS:
        pair = f"{CASE}__s{seed}"
        spec = read(out / "inputs" / pair / "spec.json")
        archived = read(FROZEN / "inputs" / pair / "spec.json")
        require(spec["config"] == archived["config"] and spec["input_sha256"] == archived["input_sha256"] and
                spec["preparation_seconds"] == archived["preparation_seconds"], "Frozen seed input differs")
        initial = JMS / spec["start_schedule"]
        check_hash(initial, spec["input_sha256"])
        initial_score = audit_schedule(read(initial), CASE)
        for key in ("cmax", "secondary"):
            close(initial_score[key], spec["start_score"][key], TARGET_TOL, "Incorrect initialization score")
        ref_file = out / "targets" / f"{pair}.json"
        ref = read(ref_file)
        session = NativeSession(spec["config"])
        try:
            for method in ("full", "fa_only"):
                path = ref_file if method == "full" else out / "cells" / f"{CASE}__fa_only__s{seed}" / "result.json"
                rec = read(path)
                require(rec["case"] == CASE and rec["seed"] == seed and
                        (method == "full" or rec["method"] == method), f"Endpoint identity mismatch at {path}")
                if method == "full":
                    stop = check_full(out, seed, ref, spec)
                    schedule = Path(ref["schedule_path"])
                    used = ref["T_R"]
                else:
                    stop = check_control(path.parent, rec, ref_file, ref, spec)
                    schedule = JMS / rec["schedule"]
                    used = rec["charged_s"]
                check_hash(schedule, rec["schedule_sha256"])
                physical = audit_schedule(read(schedule), CASE)
                close(physical["cmax"], rec["f_A"], TARGET_TOL, "Recorded primary objective differs from events")
                close(physical["secondary"], rec["f_B"], TARGET_TOL, "Recorded process objective differs from events")
                native = verify_cell(out, CASE, method, seed, schedule, physical, spec=spec, session=session)
                certificate = out / native["record"]
                detail = read(certificate)
                require(detail["valid"] and detail["full_original_domain"] and native["checked_original_rows"] > 0,
                        "Incomplete original unrestricted model certificate")
                check_hash(certificate.with_name("assignment.json.gz"), detail["assignment_sha256"])
                rows.append(dict(case=CASE, seed=seed, method=method, f_A=physical["cmax"], f_B=physical["secondary"],
                                 charged_s=used, paired_cap_s=ref["T_R"], reference_fA=ref["fA_R"],
                                 initial_f_A=initial_score["cmax"], initial_f_B=initial_score["secondary"],
                                 preparation_s=spec["preparation_seconds"], first_hit_s=rec.get("hit_time_seconds"),
                                 hit_source=rec.get("hit_source"), stop=stop, physical_checks=physical["physical_checks"],
                                 original_rows=native["checked_original_rows"], endpoint=path.relative_to(out).as_posix(),
                                 endpoint_sha256=digest(path), schedule_sha256=rec["schedule_sha256"],
                                 certificate=native["record"], certificate_sha256=digest(certificate)))
                print(f"Verified {len(rows)}/6: {method}, seed {seed}, f_A={physical['cmax']:.12g}, "
                      f"f_B={physical['secondary']:.12g}, t={used:.6f}/{ref['T_R']:.6f}, {stop}", flush=True)
        finally:
            session.close()
    groups = []
    for method in ("full", "fa_only"):
        group = dict(case=CASE, method=method)
        for field in ("f_A", "f_B", "charged_s"):
            value = mean(r[field] for r in rows if r["method"] == method)
            group["mean_" + field] = value
            group["table_" + field] = f"{value:.2f}"
        groups.append(group)
    write_csv(out / "by_seed.csv", rows)
    write_csv(out / "summary.csv", groups)
    proof = dict(complete=True, verified=len(rows), expected=6, target_absolute_tolerance_s=TARGET_TOL,
                 aggregation="Arithmetic means over seeds 1, 2, 3 before rounding to two decimals.",
                 protocol_sha256=digest(out / "protocol.json"), verifier_sha256=digest(Path(__file__)),
                 files={f: digest(out / f) for f in ("by_seed.csv", "summary.csv")}, means=groups)
    tmp = out / "validation.json.tmp"
    tmp.write_text(json.dumps(proof, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(out / "validation.json")
    print(json.dumps(groups, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=JMS / "results" / HERE.name)
    run(parser.parse_args().output.resolve())
