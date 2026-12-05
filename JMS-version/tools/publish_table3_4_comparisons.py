"""Render the manuscript's comparison rows from the verified run ledgers."""
import argparse
import csv
from decimal import Decimal, ROUND_HALF_UP
import gzip
import hashlib
import math
from pathlib import Path
from statistics import mean

JMS = Path(__file__).resolve().parents[1]
TABLES = JMS / "tables"
RESULTS = JMS / "results"
SELECTORS = {"SCIP default": "SCIP默认", "HEM": "HEM", "RL-DMCT-S": "RL-DMCT-S"}
METHODS = {"A": r"仅$f_A$", "B": r"仅$f_B$", "SCIP": "顺序SCIP", "RL-DMCT": "逐步开放", "Table2": "表2参照"}
CASES = ("A3", "B3", "B6", "C3", "C6", "D3", "D6")


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def keyed(rows, *fields):
    indexed = {tuple(row[field] for field in fields): row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError(f"Repeated row key in {fields}")
    return indexed


def write_rows(name, rows):
    (TABLES / name).write_text("".join(" & ".join(row) + r"\\" + "\n" for row in rows), encoding="utf-8")


def number(value):
    rounded = Decimal(str(value)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return format(rounded, "f").rstrip("0").rstrip(".") if rounded else "0"


def objective_pair(row):
    return f"$({number(row['f_A'])},{number(row['f_B'])})$"


def publish_cut():
    directory = RESULTS / "table3_fixed_cut_20261201"
    runs = keyed(read_csv(directory / "by_seed.csv"), "instance", "selector", "solver_seed")
    summaries = keyed(read_csv(directory / "summary.csv"), "instance", "selector")
    assert len(runs) == 18 and len(summaries) == 6
    table, appendix = [], []
    for instance in ("B3", "B6"):
        for seed in ("1", "2", "3"):
            matched = [runs[instance, selector, seed] for selector in SELECTORS]
            assert len({r["lp_sha256"] for r in matched}) == len({r["warm_sha256"] for r in matched}) == 1
            assert all(float(r["budget_s"]) == 300 for r in matched)
            appendix.append([instance, seed, *(f"{float(r['pdi_pct_s']):.2f}" for r in matched)])
    for instance in ("B3", "B6"):
        for selector, label in SELECTORS.items():
            summary = summaries[instance, selector]
            matched = [runs[instance, selector, str(seed)] for seed in (1, 2, 3)]
            hits = sum(r["actual_f_A"] != "" and float(r["actual_f_A"]) <= float(r["target_f_A"]) + 1e-4 for r in matched)
            joint = sum(r["actual_f_A"] != "" and float(r["actual_f_A"]) <= float(r["target_f_A"]) + 1e-4
                        and float(r["actual_f_B"]) <= float(r["target_f_B"]) + 1e-4 for r in matched)
            pdi = mean(float(r["pdi_pct_s"]) for r in matched)
            assert math.isclose(float(summary["mean_pdi_pct_s"]), pdi, abs_tol=1e-5)
            assert int(summary["objective_A_hits"]) == hits and int(summary["repeats"]) == 3
            assert int(summary["joint_hits"]) == joint
            table.append([instance, label, f"{pdi:.2f}", f"{hits}/3", f"{joint}/3"])
    write_rows("table3_fixed_cut_rows.tex", table)
    write_rows("table3_cut_seed_rows.tex", appendix)


def publish_objectives(directory):
    scores = keyed(read_csv(directory / "endpoints.csv"), "id", "method")
    grid = {row["id"]: row for row in read_csv(RESULTS / "table2_42_20261201/threshold_cells.csv")
            if row["selected"] == "True"}
    assert len(scores) == len(CASES) * len(METHODS)
    table, components = [], []
    for case in CASES:
        reference = scores[case, "Table2"]
        assert reference["schedule_sha256"] == grid[case]["schedule_sha256"]
        for name in ("f_A", "f_B"):
            assert math.isclose(float(reference[name]), float(grid[case][name]), abs_tol=2e-4)
        for arm in METHODS:
            row = scores[case, arm]
            raw = (JMS / row["schedule"]).read_bytes()
            fingerprints = {hashlib.sha256(raw).hexdigest()}
            if raw.startswith(b"\x1f\x8b"):
                fingerprints.add(hashlib.sha256(gzip.decompress(raw)).hexdigest())
            assert row["schedule_sha256"] in fingerprints
            decomposition = sum(float(row[k]) for k in ("mean", "square_penalty", "clean_deficit"))
            assert math.isclose(decomposition, float(row["f_B"]), abs_tol=2e-4)
            if case in ("D3", "D6"):
                components.append([case, METHODS[arm], *(number(row[k]) for k in
                                   ("mean", "spread", "square_penalty", "clean_deficit", "f_B"))])
        table.append([case, *(objective_pair(scores[case, arm]) for arm in METHODS)])
    write_rows("table4_objective_rows.tex", table)
    write_rows("table4_process_rows.tex", components)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("part", choices=("cut", "objectives", "all"), default="all", nargs="?")
    parser.add_argument("--objective-dir", type=Path, default=RESULTS / "table4_objectives_20261201")
    args = parser.parse_args()
    if args.part in ("cut", "all"):
        publish_cut()
    if args.part in ("objectives", "all"):
        publish_objectives(args.objective_dir)
