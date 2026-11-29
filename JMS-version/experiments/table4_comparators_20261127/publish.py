"""Replay fixed-budget Table 4 endpoints, aggregate complete triplets and render panel B."""
import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import statistics
import sys
import uuid

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "lex_campaign_20261127"))
from campaign_audit import CASES, TOL, audit_schedule, read
from inputs import case_spec

METHODS = {"fa_only": r"仅 $f_A$", "fb_only": r"仅 $f_B$", "nsga2": "NSGA-II",
           "lex_scip": "顺序 SCIP", "rl_lex": "RL-DMCT"}
SEEDS = (1, 2, 3)
PRIMARY_TOL = 1e-6 + 1e-9
SECONDARY_TOL = 1e-6
BUDGET = 240.
RAW_FIELDS = ("case", "n", "h", "method", "seed", "f_A", "f_B", "mean_residence",
              "residence_range", "clean_deficit", "elapsed_seconds", "stop_reason",
              "physical_checks", "priority_turns", "endpoint", "input_sha256", "schedule_sha256")
MOMENTS = ("case", "n", "h", "method", "seeds", "mean_f_A", "sd_f_A", "mean_f_B", "sd_f_B")
PAIRS = ("case", "seed", "comparator", "rl_f_A", "rl_f_B", "other_f_A", "other_f_B", "outcome", "deciding_objective")
FRONT = ("case", "seed", "index", "selected", "f_A", "f_B", "physical_checks", "schedule_sha256_json")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == content:
        return
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temp.write_bytes(content)
    temp.replace(path)


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf8")


def csv_bytes(rows, fields):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def check_point(schedule, recorded, spec):
    cfg = schedule["config"]
    if any(cfg.get(k) != spec["config"].get(k) for k in set(cfg) | set(spec["config"])
           if k not in ("max_pairs", "max_cycles")):
        raise ValueError(f"Equipment or product qualification differs for {spec['key']}")
    observed = audit_schedule(schedule, spec["key"])
    for key in ("cmax", "secondary"):
        if not math.isfinite(recorded[key]) or abs(observed[key] - recorded[key]) > TOL:
            raise ValueError(f"Event objective mismatch for {spec['key']}: {key}")
    return observed


def audit_front(state, final, record, spec, seed):
    identity = state["identity"]
    if (identity["instance"], identity["seed"], identity["input_sha256"]) != (
            spec["key"], seed, spec["input_sha256"]):
        raise ValueError("NSGA-II front is associated with a different case/seed")
    front = state["front"]
    if not front or record["empirical_front"] != [entry["metrics"] for entry in front]:
        raise ValueError("NSGA-II front metrics differ from the archived individuals")
    rows = []
    points = set()
    for i, entry in enumerate(front):
        measured = check_point(entry["schedule"], entry["metrics"], spec)
        point = (round(measured["cmax"], 7), round(measured["secondary"], 7))
        if any((a <= point[0] and b <= point[1]) or (a >= point[0] and b >= point[1]) for a, b in points):
            raise ValueError("Duplicate or dominated individual in empirical front")
        points.add(point)
        rows.append(dict(case=spec["key"], seed=seed, index=i, selected=False, f_A=measured["cmax"],
                         f_B=measured["secondary"], physical_checks=measured["physical_checks"],
                         schedule_sha256_json=hashlib.sha256(json_bytes(entry["schedule"])).hexdigest()))
    shortest = min(row["f_A"] for row in rows)
    epsilon = record["lexicographic_primary_tolerance"]
    if abs(epsilon - 1e-6) > 1e-9:
        raise ValueError("Unexpected primary tolerance in NSGA-II representative selection")
    best = min((row for row in rows if row["f_A"] <= shortest + epsilon),
               key=lambda row: (row["f_B"], row["f_A"]))
    if final != front[best["index"]]["schedule"]:
        raise ValueError("Selected NSGA-II schedule differs from the lexicographic representative")
    best["selected"] = True
    return rows


def audit_result(out, key, method, seed, spec, audit_signature):
    cell = out / "cells" / f"{key}__{method}__s{seed}"
    path = cell / "result.json"
    if not path.is_file():
        return None
    result = read(path)
    if (result["case"], result["method"], result["seed"], result["input_sha256"], result["budget_seconds"]) != (
            key, method, seed, spec["input_sha256"], BUDGET):
        raise ValueError(f"Cell identity or comparison budget mismatch: {path}")
    elapsed = result["elapsed_seconds"]
    if not math.isfinite(elapsed) or elapsed < 0 or elapsed > BUDGET + .02:
        raise ValueError(f"Invalid charged time: {cell}")
    endpoint = (cell / result["endpoint"]).resolve()
    if not endpoint.is_relative_to((cell / "artifacts").resolve()):
        raise ValueError(f"Endpoint escapes its cell: {endpoint}")
    if sha(endpoint) != result["endpoint_sha256"]:
        raise ValueError(f"Endpoint hash mismatch: {endpoint}")
    meta = read(endpoint)
    if meta["key"] != cell.name:
        raise ValueError(f"Endpoint belongs to another cell: {endpoint}")
    files = meta["hashes"]
    if "schedule.json.gz" not in files or not set(files) <= {"schedule.json.gz", "assignment.json.gz"}:
        raise ValueError(f"Missing or unexpected endpoint file: {endpoint}")
    if any(sha(endpoint.parent / n) != digest for n, digest in files.items()):
        raise ValueError(f"Endpoint data hash mismatch: {endpoint}")
    record = meta["record"]
    if (record["method"] != method or record["valid"] is not True
            or result["metrics"] != record["metrics"]):
        raise ValueError(f"Invalid endpoint identity: {endpoint}")
    signature = dict(result_sha256=sha(path), input_sha256=spec["input_sha256"], auditor=audit_signature)
    cache = out / "publication_validation" / f"{cell.name}.json"
    if cache.is_file():
        previous = read(cache)
        if previous["signature"] == signature:
            return previous
    schedule = read(endpoint.parent / "schedule.json.gz")
    measured = check_point(schedule, record["metrics"], spec)
    front = []
    if method == "nsga2":
        front = audit_front(read(endpoint.parent / "assignment.json.gz"), schedule, record, spec, seed)
    row = dict(case=key, n=spec["n"], h=spec["h"], method=method, seed=seed,
               f_A=measured["cmax"], f_B=measured["secondary"], mean_residence=measured["mean_residence"],
               residence_range=measured["residence_range"], clean_deficit=measured["clean_deficit"],
               elapsed_seconds=elapsed, stop_reason=result["stop_reason"], physical_checks=measured["physical_checks"],
               priority_turns=measured["priority_turns"], endpoint=endpoint.relative_to(out).as_posix(),
               input_sha256=spec["input_sha256"], schedule_sha256=files["schedule.json.gz"])
    audited = dict(signature=signature, row=row, front=front)
    write(cache, json_bytes(audited))
    return audited


def compare(ours, other):
    for key, tolerance in (("f_A", PRIMARY_TOL), ("f_B", SECONDARY_TOL)):
        delta = ours[key] - other[key]
        if abs(delta) > tolerance:
            return ("win" if delta < 0 else "loss"), key
    return "tie", "both"


def aggregate(raw):
    indexed = {(r["case"], r["method"], r["seed"]): r for r in raw}
    metrics, pairs = [], []
    for case in CASES:
        for method in METHODS:
            group = [indexed.get((case, method, seed)) for seed in SEEDS]
            if not all(group):
                continue
            item = dict(case=case, n=group[0]["n"], h=group[0]["h"], method=method, seeds=3)
            for key in ("f_A", "f_B"):
                values = [row[key] for row in group]
                item["mean_" + key] = statistics.fmean(values)
                item["sd_" + key] = statistics.stdev(values)
            metrics.append(item)
            rl = [indexed.get((case, "rl_lex", seed)) for seed in SEEDS]
            if method == "rl_lex" or not all(rl):
                continue
            for ours, other in zip(rl, group):
                outcome, deciding = compare(ours, other)
                pairs.append(dict(case=case, seed=ours["seed"], comparator=method, rl_f_A=ours["f_A"],
                                  rl_f_B=ours["f_B"], other_f_A=other["f_A"], other_f_B=other["f_B"],
                                  outcome=outcome, deciding_objective=deciding))
    return metrics, pairs


def fmt(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def tex_panel(metrics):
    grid = {(r["case"], r["method"]): r for r in metrics}
    lines = [r"\par\smallskip", r"{\centering\small",
             r"\textbf{B\quad 允许产品优先卸片时的固定预算比较}\par\smallskip",
             r"\setlength{\tabcolsep}{3pt}",
             r"\begin{tabular*}{\linewidth}{@{\extracolsep{\fill}}cccccccc@{}}\toprule",
             "片数 & $H$ & 目标 & " + " & ".join(METHODS.values()) + r"\\\midrule"]
    for case, (n, h, _) in CASES.items():
        for obj in ("f_A", "f_B"):
            entries = [fmt(grid[case, m]["mean_" + obj]) if (case, m) in grid else "—" for m in METHODS]
            label = f"\\multirow{{2}}{{*}}{{{n}}} & \\multirow{{2}}{{*}}{{{h}}}" if obj == "f_A" else "&"
            lines.append(f"{label} & ${obj}$ & " + " & ".join(entries) + r"\\")
    lines += [r"\bottomrule\end{tabular*}\par}",
              r"\smallskip{\footnotesize 每格为三个配对种子的均值，$f_A$ 以秒计，$f_B$ 以等效秒计。"
              + ("破折号表示该格尚未取得三个核验结果。" if len(grid) < len(CASES)*len(METHODS) else "") + r"\par}"]
    return "\n".join(lines) + "\n"


def publish(out, paper_dir=None):
    out = Path(out).resolve()
    signature = {str(p.relative_to(JMS)): sha(p) for p in (
        Path(__file__).resolve(), HERE.parent / "lex_campaign_20261127/campaign_audit.py",
        HERE.parent / "terminal_unload_20261125/replay_events.py",
        JMS / "model4_pjob_nonprocessing_20261103/validate.py",
        JMS / "model4_pjob_nonprocessing_20261103/physical_validate.py")}
    raw, front = [], []
    for case in CASES:
        spec = case_spec(case)
        for method in METHODS:
            for seed in SEEDS:
                cell = audit_result(out, case, method, seed, spec, signature)
                if cell:
                    raw.append(cell["row"])
                    front.extend(cell["front"])
    metrics, pairs = aggregate(raw)
    counts = {}
    notes = []
    for method in METHODS:
        matched = [r for r in pairs if r["comparator"] == method]
        if not matched:
            continue
        tally = {k: sum(r["outcome"] == k for r in matched) for k in ("win", "tie", "loss")}
        counts[method] = dict(matched_seeds=len(matched), **tally)
        notes.append(f"与{METHODS[method]}的{len(matched)}组配对结果中，"
                     f"RL-DMCT按字典序取得{tally['win']}胜、{tally['tie']}平、{tally['loss']}负。")
    report = dict(expected_runs=75, audited_runs=len(raw), complete_triplets=len(metrics),
                  expected_triplets=25, complete=len(raw)==75, seeds=list(SEEDS),
                  wall_budget_seconds=BUDGET, primary_tolerance=PRIMARY_TOL, secondary_tolerance=SECONDARY_TOL,
                  statistics="arithmetic mean and sample standard deviation; only complete matched triplets",
                  moments=metrics, paired_counts=counts, paired_results_text_zh=notes)
    for filename, rows, fields in [("by_seed.csv", raw, RAW_FIELDS), ("means_sd.csv", metrics, MOMENTS),
                                   ("paired_lexicographic.csv", pairs, PAIRS), ("nsga_front.csv", front, FRONT)]:
        write(out / filename, csv_bytes(rows, fields))
    write(out / "publication.json", json_bytes(report))
    panel = tex_panel(metrics).encode("utf8")
    write(out / "table4_fixed_budget.tex", panel)
    if metrics and paper_dir is not None:
        write(Path(paper_dir) / "table4_fixed_budget.tex", panel)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=JMS / "results" / HERE.name)
    parser.add_argument("--paper-dir", type=Path)
    args = parser.parse_args()
    report = publish(args.output, args.paper_dir)
    print(f"Verified {report['audited_runs']}/75 endpoints, {report['complete_triplets']}/25 complete triplets.")
