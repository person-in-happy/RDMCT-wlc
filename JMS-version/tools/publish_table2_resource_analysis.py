"""Rebuild the resource analysis and three Chinese Gantt figures from Table 2."""
from collections import Counter, defaultdict
import csv
import gzip
import json

from current_defaults_swimlane import build
from publish_table2_42 import JMS, OUT, TOL, audit_schedule, digest, fmt
from render_huber_gantt_cn import cycle_label, draw, plt
from render_submission_gantts import LABELS

LEDGER = OUT / "table2.json"
FIGURES = JMS / "figures/table2_resources_20261201"
GAMMAS = (0, 0.5, 1, 2)


def load_verified(cell):
    path = JMS / cell["schedule_path"]
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    if digest(raw) != cell["schedule_sha256"]:
        raise ValueError(f"Table 2 schedule checksum mismatch at {path}")
    schedule = json.loads(raw)
    replay = audit_schedule(schedule, schedule["config"])
    for key in ("f_A", "f_B"):
        if abs(cell[key] - replay[key]) > TOL:
            raise ValueError(f"{cell['id']} has a different event-derived {key}")
    return schedule, replay


def decompose(cell, schedule, replay):
    config = schedule["config"]
    modes = Counter(c["mode"] for c in schedule["cycles"])
    populations = {recipe: sum(p[recipe] for p in config["load_ports"].values())
                   for recipe in ("4x1", "2x2")}
    assert sum(populations.values()) == replay["products"] == cell["n"]
    assert config["cleaning_interval"] == cell["H"]
    return dict(id=cell["id"], n=cell["n"], H=cell["H"], recipe=cell["recipe"],
                n_4x1=populations["4x1"], n_2x2=populations["2x2"],
                production_4x1=modes["4x1"], production_2x2=modes["2x2"],
                clean_cycles=modes["clean"], E=replay["clean_deficit"],
                mean_residence=replay["mean_residence"], max_within_recipe_spread=replay["residence_range"],
                spread_penalty=replay["square_penalty"], f_A=replay["f_A"], f_B=replay["f_B"],
                last_explicit_operation=replay["last_operation"], physical_checks=replay["physical_checks"],
                front_first_boundaries=replay["front_first_boundaries"],
                config_sha256=replay["config_sha256"], schedule_path=cell["schedule_path"],
                schedule_sha256=cell["schedule_sha256"])


def weight_sensitivity(schedules, *, makespan_first):
    """Re-score the same physical endpoints with Table 2's tolerance at each tie."""
    winners = {}
    for gamma in GAMMAS:
        scores = {sha: d["mean_residence"] + d["spread_penalty"] + gamma * d["E"]
                  for sha, d in schedules.items()}
        makespans = {sha: d["f_A"] for sha, d in schedules.items()}
        first, second = (makespans, scores) if makespan_first else (scores, makespans)
        best_first = min(first.values())
        tied = [sha for sha, value in first.items() if value <= best_first + TOL]
        best_second = min(second[sha] for sha in tied)
        winners[str(gamma)] = sorted(sha for sha in tied if second[sha] <= best_second + TOL)
    return winners


def render(cell):
    schedule, replay = load_verified(cell)
    _, bars, _, _ = build(schedule)
    source = JMS / cell["schedule_path"]
    evidence = JMS / cell["evidence"]
    info = dict(n=cell["n"], source=cell["schedule_path"], source_sha256=digest(source.read_bytes()),
                certificate=cell["evidence"], certificate_sha256=digest(evidence.read_bytes()),
                cmax=replay["f_A"], secondary=replay["f_B"], equipment_end=max(b["end"] for b in bars))
    record = dict(summary=info, replay=replay, display=dict(intervals=len(bars)))
    def label_cycle(cycle, data, include_mode):
        label = cycle_label(cycle, data, include_mode)
        # In D1 every cycle contains four products from Pjob1, with no dummy wafers.
        if cell["id"] == "D1":
            assert label.startswith("P1[") and label.endswith("]")
            return label[3:-1].replace(":", "–")
        return label

    figure = draw(record, target=FIGURES / f"gantt_{cell['id']}.pdf", legend_labels=LABELS,
                  terminal_labels=("末片回片", "设备释放"), label_cycle=label_cycle)
    return dict(id=cell["id"], schedule_sha256=cell["schedule_sha256"], **figure)


def main():
    ledger = json.loads(LEDGER.read_bytes())
    assert len(ledger["rows"]) == 42 and len(ledger["cells"]) == 378
    by_id = defaultdict(dict)
    selected = {}
    for cell in ledger["cells"]:
        ident, sha = cell["id"], cell["schedule_sha256"]
        schedules = by_id[ident]
        if sha not in schedules:
            schedule, replay = load_verified(cell)
            schedules[sha] = decompose(cell, schedule, replay) | {"cells": []}
        d = schedules[sha]
        assert abs(d["f_A"] - cell["f_A"]) <= TOL and abs(d["f_B"] - cell["f_B"]) <= TOL
        d["cells"].append({k: cell[k] for k in ("g_A", "g_B", "lex_best", "selected", "evidence")})
        if cell["selected"]:
            if ident in selected:
                raise ValueError(f"Explicit selection of a co-maximal Table 2 endpoint is needed for {ident}")
            selected[ident] = cell
    assert len(selected) == len(by_id) == 42

    audit = {"ledger": LEDGER.relative_to(JMS).as_posix(), "ledger_sha256": digest(LEDGER.read_bytes()),
             "tolerance": TOL, "weight_unit": "equivalent seconds per unused cycle", "instances": {}}
    selected_scores = []
    for ident, schedules in by_id.items():
        assert len({d["config_sha256"] for d in schedules.values()}) == 1
        assert sum(len(d["cells"]) for d in schedules.values()) == 9
        chosen = selected[ident]
        d = schedules[chosen["schedule_sha256"]]
        selected_scores.append({k: v for k, v in d.items() if k != "cells"} |
                               {k: chosen[k] for k in ("g_A", "g_B", "primary_status", "secondary_status")})
        process_first = weight_sensitivity(schedules, makespan_first=False)
        makespan_first = weight_sensitivity(schedules, makespan_first=True)
        table2_ties = sorted(sha for sha, entry in schedules.items() if any(c["lex_best"] for c in entry["cells"]))
        assert makespan_first["1"] == table2_ties
        selected_retained = {g: chosen["schedule_sha256"] in hashes for g, hashes in makespan_first.items()}
        audit["instances"][ident] = {"endpoints": list(schedules.values()), "best_by_weight": process_first,
                                     "makespan_first_best_by_weight": makespan_first,
                                     "table2_lex_best_hashes": table2_ties,
                                     "table2_selected_retained_by_weight": selected_retained}
    (OUT / "resource_analysis.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (OUT / "selected_resource_metrics.csv").open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=selected_scores[0].keys())
        writer.writeheader()
        writer.writerows(selected_scores)

    tex = []
    for d in selected_scores:
        if d["id"] not in {"E3", "E6", "F3", "F6", "G3", "G6"}:
            continue
        values = [d["id"], f'{d["n_4x1"]}+{d["n_2x2"]}', str(d["H"]),
                  str(d["production_4x1"] + d["production_2x2"]), str(d["clean_cycles"]),
                  str(d["E"]), *(fmt(d[k]) for k in ("mean_residence", "max_within_recipe_spread", "f_A", "f_B"))]
        tex.append(" & ".join(values) + r"\\")
    (JMS / "tables/table2_scale_rows.tex").write_text("\n".join(tex) + "\n", encoding="utf-8")

    plt.rcParams.update({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
                         "axes.unicode_minus": False, "pdf.fonttype": 42})
    FIGURES.mkdir(exist_ok=True)
    charts = [render(selected[ident]) for ident in ("B4", "D1", "F3")]
    (FIGURES / "manifest.json").write_text(json.dumps(charts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("42 instances,", sum(map(len, by_id.values())), "unique within-instance endpoint hashes,", len(charts), "figures")


if __name__ == "__main__":
    main()
