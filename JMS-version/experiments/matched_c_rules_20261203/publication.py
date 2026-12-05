"""Audit the 45 paired Table 3b endpoints and optionally publish bilingual panel fragments."""

import argparse
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
from statistics import mean, stdev
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PAPER = HERE.parents[1]
CASES = ("B6", "D6", "E6")
SEEDS = (1, 2, 3)
METHODS = ("full", "no_rerank", "no_spbs", "hem", "scip")
# Global lower bounds used in the manuscript. Stage B's local solver dual
# applies only to its own fixed handoff and is not a cross-method reference.
BOUNDS = {"B6": (397., 3.46875), "D6": (810., 3.404296875), "E6": (1884., 3.3942)}
TOL_OBJECTIVE = 1e-4
TOL_TIME = .01
FULL_CAP = 3600.


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load(path):
    return json.loads(path.read_bytes())


def cell(case, seed, method):
    return f"{case}__s{seed}__{method}"


def verify_one(folder, key, protocol, full, cfg, lower, stages):
    case, seed, method = key
    result_path = folder / "result.json"
    request = load(folder / "request.json")
    spec = load(folder / "spec.json")
    result = load(result_path)
    cap = full["charged_s"] if full else FULL_CAP
    reference = full["result_sha256"] if full else None
    for record in (request, spec, result):
        require(tuple(record[n] for n in ("case", "seed", "method")) == key, "Cell identity differs")
        require(float(record["cap_s"]) == cap, "Time limit differs from the seed-matched reference")
    require(request["full_result_sha256"] == reference, "Pairing record references another endpoint")
    require(request["worker_sha256"] == protocol["worker_sha256"], "Unregistered worker")
    for record in (spec, result):
        require(record["source_sha256"] == protocol["source_sha256"] and
                record.get("reference_sha256") == reference, "Implementation or reference fingerprint differs")
        require(record["gap_A"] == .01 and record["gap_B"] == .01 and
                record["secondary_scope"] == "fixed handoff structure", "Search rule differs")
    primary = load(folder / "primary/primary_state.json")
    stage_b = result["stage_B"]
    used = result["charged_s"]
    times = (result["preparation_s"], result["stage_A_s"], stage_b["charged_s"])
    require(all(math.isfinite(t) and t >= 0 for t in (*times, used)) and
            0 < used <= cap + .001 and abs(sum(times) - used) <= .001, "Unexplained charged time")
    require(primary["status"] == result["primary_status"] and primary["status"] in ("gap_met", "time_limit") and
            primary["used_s"] == times[1] and primary["lower"] == result["primary_lower"], "Primary endpoint differs")
    require(primary["identity"]["lower"] == lower and lower == BOUNDS[case][0], "Global makespan reference differs")
    require(primary["calls"] == result["actual_cut_calls"] and isinstance(primary["calls"], int) and
            primary["calls"] >= 0, "Invalid selector-call count")
    require(result["valid"] is True and result["replay"]["valid"] is True, "Missing valid physical replay")
    require(result["schedule_sha256"] == digest(folder / "schedule.json.gz"), "Endpoint schedule hash mismatch")
    schedule = stages.read(folder / "schedule.json.gz")
    replay = stages.audit_schedule(schedule, cfg)
    require(replay["valid"] and replay["physical_checks"] == result["replay"]["physical_checks"] > 0 and
            replay["config_sha256"] == result["replay"]["config_sha256"], "Independent physical replay differs")
    for metric in ("f_A", "f_B"):
        require(math.isclose(replay[metric], result[metric], rel_tol=0, abs_tol=TOL_OBJECTIVE) and
                math.isclose(replay[metric], result["replay"][metric], rel_tol=0, abs_tol=TOL_OBJECTIVE),
                f"{metric} differs from independent replay")
    handoff_path = Path(primary["schedule_path"])
    # Primary records its absolute path; archived campaigns can be moved intact.
    primary_folder = folder / "primary"
    if handoff_path.parent.name == "primary":
        handoff_path = primary_folder / handoff_path.name
    else:
        handoff_path = primary_folder / handoff_path.parent.name / handoff_path.name
    require(digest(handoff_path) == primary["schedule_sha256"], "Primary handoff schedule hash mismatch")
    handoff = stages.read(handoff_path)
    handoff_replay = stages.audit_schedule(handoff, cfg)
    require(math.isclose(handoff_replay["f_A"], primary["f_A"], abs_tol=TOL_OBJECTIVE, rel_tol=0),
            "Invalid makespan at handoff")
    identity = primary["identity"]
    require((identity["case"], identity["seed"], identity["arm"]) == key and identity["gap"] == .01 and
            identity["source_sha256"] == protocol["source_sha256"]["primary.py"] and
            abs(identity["budget_s"] + times[0] - cap) < .001, "Primary scope, version or budget differs")
    if primary["status"] == "time_limit":
        require(abs(used - cap) <= .05 and stage_b["status"] == "no_remaining_budget",
                "Primary timeout did not exhaust this run's cap")
        require(schedule == handoff, "No secondary search: final schedule differs from primary")
    else:
        require(primary["f_A"] <= 1.01 * primary["lower"] + 1e-7, "Uncertified 1% handoff")
        require(load(folder / "secondary.json") == stage_b and
                digest(folder / "secondary_schedule.json.gz") == stage_b["schedule_sha256"] and
                primary["schedule_sha256"] == stage_b["handoff_sha256"] and
                stages.read(folder / "secondary_schedule.json.gz") == schedule, "Fixed-structure endpoint mismatch")
        stages.audit_structure(handoff, schedule)
    require(all(replay[m] >= bound - TOL_OBJECTIVE for m, bound in zip(("f_A", "f_B"), BOUNDS[case])),
            "Replayed endpoint falls below a manuscript global bound")
    return dict(case=case, seed=seed, method=method, cap_s=cap, charged_s=used,
                preparation_s=times[0], stage_A_s=times[1], stage_B_s=times[2],
                primary_status=primary["status"], secondary_status=stage_b["status"],
                actual_cut_calls=primary["calls"], f_A=replay["f_A"], f_B=replay["f_B"],
                gap_A_ref_pct=100 * (replay["f_A"] / BOUNDS[case][0] - 1),
                gap_B_ref_pct=100 * (replay["f_B"] / BOUNDS[case][1] - 1),
                critical_A_lower=primary["lower"], fixed_B_lower=stage_b.get("lower"),
                schedule_sha256=result["schedule_sha256"], result_sha256=digest(result_path),
                reference_sha256=reference)


def audit(root):
    keys = [(c, s, m) for c in CASES for s in SEEDS for m in METHODS]
    history = root/"B6_from_3c"
    folders = {k:(history if k[0]=="B6" else root)/"cells"/cell(*k) for k in keys}
    missing = [cell(*k) for k in keys if not (folders[k]/"result.json").is_file()]
    status = dict(state="pending" if missing else "complete", present=len(keys)-len(missing),
                  expected=len(keys), missing=missing)
    if missing:
        return status, []
    import stages
    import historical_b6
    verified_history = historical_b6.build(history, False)
    protocol = load(root / "protocol.json")
    sources = {name: digest(HERE / name) for name in ("worker.py", "stages.py", "primary.py")}
    require(protocol["scheme"] == "one-percent-paired-c" and float(protocol["full_cap_s"]) == FULL_CAP and
            protocol["source_sha256"] == sources and protocol["worker_sha256"] == sources["worker.py"],
            "Campaign does not match the registered 3600-second protocol or source fingerprints")
    configs = {case: stages.case_config(case) for case in CASES}
    rows, full = [], {}
    for case, seed, method in keys:
        name = cell(case, seed, method)
        folder = folders[case,seed,method]
        result_path=folder/"result.json"
        try:
            if case=="B6":
                result=load(result_path)
                fields=("case","seed","method","cap_s","charged_s","preparation_s","stage_A_s","stage_B_s",
                        "primary_status","secondary_status","actual_cut_calls","f_A","f_B","critical_A_lower",
                        "fixed_B_lower","schedule_sha256","reference_sha256")
                row={k:result[k] for k in fields}
                row["gap_A_ref_pct"]=100*(row["f_A"]/BOUNDS[case][0]-1)
                row["gap_B_ref_pct"]=100*(row["f_B"]/BOUNDS[case][1]-1)
                row.update(result_sha256=verified_history["results_sha256"][name],evidence_source=result["kind"],
                           historical_observer_rounds=result["historical_observer_rounds"])
            else:
                row = verify_one(folder, (case, seed, method), protocol,
                                 None if method == "full" else full[case, seed], *configs[case], stages)
                row.update(evidence_source="current_native_run", historical_observer_rounds=None)
            row["result_path"]=str(result_path.resolve())
        except (KeyError, ValueError, OSError, TypeError, AssertionError) as exc:
            raise ValueError(f"{name}: {exc}") from exc
        if method == "full":
            full[case, seed] = row
            quality = time_ok = both = strict = None
        else:
            ref = full[case, seed]
            quality = all(ref[v] <= row[v] + TOL_OBJECTIVE for v in ("f_A", "f_B"))
            time_ok = ref["charged_s"] <= row["charged_s"] + TOL_TIME
            both = quality and time_ok
            strict = both and (ref["charged_s"] < row["charged_s"] - TOL_TIME or
                               any(ref[v] < row[v] - TOL_OBJECTIVE for v in ("f_A", "f_B")))
        row.update(full_quality_no_worse=quality, full_time_no_longer=time_ok,
                   full_all_no_worse=both, full_strict_in_at_least_one=strict)
        rows.append(row)
    return status, rows


def summary(rows):
    output = []
    for case in CASES:
        for method in METHODS:
            members = [r for r in rows if (r["case"], r["method"]) == (case, method)]
            require([r["seed"] for r in members] == list(SEEDS), "Incomplete paired summary")
            row = dict(case=case, method=method, seeds=len(members))
            for metric in ("f_A", "f_B", "charged_s", "actual_cut_calls", "gap_A_ref_pct", "gap_B_ref_pct"):
                values = [r[metric] for r in members]
                row[metric + "_mean"] = mean(values) if all(v is not None for v in values) else None
                if metric in ("f_A", "f_B"):
                    row[metric + "_sample_sd"] = stdev(values)
            for metric in ("full_quality_no_worse", "full_time_no_longer", "full_all_no_worse",
                           "full_strict_in_at_least_one"):
                row[metric + "_seeds"] = None if method == "full" else sum(r[metric] for r in members)
            output.append(row)
    return output


def panel(rows, chinese):
    if chinese:
        labels = ("RL-DMCT", "关闭重排", "移除分层改进", "HEM", "SCIP默认")
    else:
        labels = ("RL-DMCT", "No reranking", "No SPBS refinement", "HEM", "Default SCIP")
    names = dict(zip(METHODS, labels))
    lines = []
    for r in rows:
        if r["method"] == "full":
            if r["case"] != CASES[0]:
                lines.append(r"\midrule")
            lines.append(r"\multicolumn{7}{c}{" + r["case"] + r"}\\\addlinespace[2pt]")
        objectives = [r"\({:.2f}\pm{:.2f}\)".format(r[key+"_mean"], r[key+"_sample_sd"]) for key in ("f_A", "f_B")]
        rounds=r["actual_cut_calls_mean"]
        values = [names[r["method"]], *objectives, f"{r['charged_s_mean']:.2f}", "---" if rounds is None else f"{rounds:.2f}",
                  r"\(({:.2f},{:.2f})\)".format(r["gap_A_ref_pct_mean"], r["gap_B_ref_pct_mean"]),
                  "---" if r["method"] == "full" else f"{r['full_all_no_worse_seeds']}/3"]
        lines.append(" & ".join(values) + r"\\")
    return "\n".join([*lines, ""])


def csv_text(rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue()


def publish(target, rows):
    aggregated = summary(rows)
    content = {"by_seed.csv": csv_text(rows), "summary.csv": csv_text(aggregated),
               "table3b_cn.tex": panel(aggregated, True), "table3b_en.tex": panel(aggregated, False)}
    certificate = dict(state="complete", expected=45, validated=len(rows), physical_replays=len(rows),
                       source_sha256={n: digest(HERE/n) for n in ("publication.py", "historical_b6.py","historical_secondary.py",
                                                                  "worker.py", "primary.py", "stages.py")},
                       results_sha256={cell(r["case"], r["seed"], r["method"]):r["result_sha256"] for r in rows},
                       result_paths={cell(r["case"],r["seed"],r["method"]):r["result_path"] for r in rows},
                       artifacts_sha256={n: hashlib.sha256(v.encode("utf-8")).hexdigest() for n,v in content.items()},
                       global_reference_bounds=BOUNDS, objective_tolerance=TOL_OBJECTIVE, time_tolerance_s=TOL_TIME,
                       full_reference_cap_s=FULL_CAP)
    content["validation.json"] = json.dumps(certificate, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if target.exists():
        for name, value in content.items():
            require((target / name).read_bytes() == value.encode("utf-8"),
                    f"Existing publication differs: {target / name}")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".table3b_") as temp:
        draft = Path(temp) / "publication"
        draft.mkdir()
        for name, value in content.items():
            (draft / name).write_bytes(value.encode("utf-8"))
        os.rename(draft, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, default=PAPER / "results" / HERE.name)
    parser.add_argument("--publish", nargs="?", const="", metavar="DIRECTORY",
                        help="Write two TeX panels and two CSVs after all 45 endpoints pass; defaults to campaign/publication.")
    args = parser.parse_args()
    root = args.campaign.resolve()
    try:
        status, rows = audit(root)
        if rows:
            controls = [r for r in rows if r["method"] != "full"]
            status.update(comparisons=len(controls), full_all_no_worse=sum(r["full_all_no_worse"] for r in controls),
                          full_strict_in_at_least_one=sum(r["full_strict_in_at_least_one"] for r in controls))
            if args.publish is not None:
                target = Path(args.publish).resolve() if args.publish else root / "publication"
                publish(target, rows)
                status["publication"] = str(target)
    except (KeyError, ValueError, OSError, TypeError, AssertionError) as exc:
        print(json.dumps(dict(state="invalid", error=str(exc)), ensure_ascii=False))
        return 1
    print(json.dumps(status, ensure_ascii=False))
    return 0 if rows else 2


if __name__ == "__main__":
    sys.exit(main())
