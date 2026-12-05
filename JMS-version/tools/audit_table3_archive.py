"""Read-only replay of the archived B6 ablation and the compatible A3 selector runs."""
from collections import defaultdict
import csv
import gzip
import json
from pathlib import Path

from publish_table2_42 import JMS, OUT, TOL, audit_schedule, digest

ARCHIVE = JMS / "results/formal_ablation_20261117_r1"
ONE_PERCENT = JMS / "results/table5_one_percent_20261124/protocol.json"
PAIRED = JMS / "results/table4_table5_equal_time_20261129/table5_by_seed.csv"
ORIGINAL = JMS / "results/square_residence_20261125/table5/table5_seeds.csv"
OUTPUT = JMS / "results/table2_downstream_20261201/legacy_table3"


def read(path):
    return json.loads(path.read_bytes())


def signature(path):
    return {"path": path.relative_to(JMS.parent).as_posix(), "sha256": digest(path.read_bytes())}


def read_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def write_rows(name, rows):
    with (OUTPUT / name).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def audit_b6(config, protocol):
    baselines = {(r["arm"], r["seed"]): r for r in read_rows(ORIGINAL)}
    paired = {(r["method"], r["seed"]): r for r in read_rows(PAIRED)}
    cases = []
    for (arm, seed), original in baselines.items():
        row = paired.get((arm, seed), original)
        source = JMS / row["source"]
        directory = source.parent / "endpoint" if source.is_file() else source
        path = directory / "schedule.json"
        certificate = next(f for f in (directory / "primary.json", directory / "result.json") if f.exists())
        record = read(certificate)
        assert record["replay"]["valid"]
        assert digest(path.read_bytes()) == row["schedule_sha256"]
        replay = audit_schedule(read(path), config)
        assert all(abs(replay[k] - float(row[k])) <= TOL for k in ("f_A", "f_B"))
        original_path = JMS / original["source"] / "schedule.json"
        assert digest(original_path.read_bytes()) == original["schedule_sha256"]
        first = audit_schedule(read(original_path), config)
        assert all(abs(first[k] - float(original[k])) <= TOL for k in ("f_A", "f_B"))
        assert int(row["rows"]) == 71940
        assert abs(float(row["used_s"]) - float(row["budget_s"])) <= TOL
        cases.append(dict(id="B6", method=arm, seed=int(seed), g_A=protocol["gap_A"], g_B=protocol["gap_B"],
                          first_stop_f_A=first["f_A"], first_stop_f_B=first["f_B"],
                          first_stop_s=original["used_s"], paired_endpoint_f_A=replay["f_A"],
                          paired_endpoint_f_B=replay["f_B"], paired_budget_s=row["budget_s"],
                          zero_gap_restart_s=float(row.get("additional_s", 0)), cut_rounds=int(row["cut_rounds"]),
                          original_rows=int(row["rows"]), physical_checks=replay["physical_checks"],
                          schedule_path=path.relative_to(JMS).as_posix(), schedule_sha256=row["schedule_sha256"],
                          certificate_path=certificate.relative_to(JMS).as_posix(),
                          certificate_sha256=digest(certificate.read_bytes()),
                          first_stop_path=original_path.relative_to(JMS).as_posix(),
                          first_stop_sha256=original["schedule_sha256"]))
    assert len(cases) == 15
    return sorted(cases, key=lambda r: (r["method"], r["seed"]))


def audit_a3(configs, target):
    campaign = read(ARCHIVE / "campaign.json")
    matches = {}
    for case in campaign["cases"]:
        cfg = case["config"]
        if sum(sum(v.values()) for v in cfg["load_ports"].values()) != 2:
            continue
        matches[case["case"]] = {ident: sorted(k for k in set(cfg) | set(other) if cfg.get(k) != other.get(k))
                                 for ident, other in configs.items() if ident.startswith("A")}
    compatible = [(name, ident) for name, comp in matches.items() for ident, diffs in comp.items() if not diffs]
    assert compatible == [("D_n2_mixed", "A3")]
    rows = []
    starts = defaultdict(set)
    for r in read(ARCHIVE / "summary/rows.json"):
        if (r["case"] != compatible[0][0] or r["suite"] != "ablation" or r["total_budget"] != 60 or
                r["arm"] not in ("proposed_spbs", "hem_spbs", "scip_spbs")):
            continue
        assert r["valid"] and r["budget_eligible"] and r["init_budget"] == 12 and r["budget"] == 48
        directory = ARCHIVE / "runs" / r["id"]
        source = directory / "result.json"
        data = read(source)
        assert digest(source.read_bytes()) == r["result_sha256"]
        assert data["original_model_check"] and data["validation"]["valid"]
        replay = audit_schedule(data, configs["A3"])
        assert abs(replay["f_A"] - r["metrics"]["cmax"]) <= TOL
        start = read(directory / "input.json")
        assert digest(Path(start["path"]).read_bytes()) == start["sha256"] == r["source_assignment_sha256"]
        starts[r["seed"]].add(start["sha256"])
        trace = read(directory / "trace.json")
        earliest = min((e["allocated_budget_time"] for e in trace
                        if e["allocated_budget_time"] <= 60 and e["cmax"] <= target["f_A"] + TOL), default=None)
        rows.append(dict(id="A3", method=r["method"], training_seed=r["training_seed"], solver_seed=r["seed"],
                         init_s=12, solve_s=48, f_A=replay["f_A"], f_B=replay["f_B"], target_f_A=target["f_A"],
                         target_f_B=target["f_B"], target_time_s=earliest, common_start_sha256=start["sha256"],
                         config_sha256=replay["config_sha256"], physical_checks=replay["physical_checks"],
                         source=source.relative_to(JMS).as_posix(), source_sha256=r["result_sha256"],
                         trace_sha256=digest((directory/"trace.json").read_bytes()),
                         solver_log_sha256=digest((directory/"solver.log").read_bytes())))
    assert len(rows) == 21 and len(starts) == 3 and all(len(x) == 1 for x in starts.values())
    return matches, rows


def main():
    ledger = OUT / "table2.json"
    configs, chosen = {}, {}
    for cell in read(ledger)["cells"]:
        ident = cell["id"]
        if cell["selected"] and (ident.startswith("A") or ident == "B6"):
            source = JMS / cell["schedule_path"]
            raw = gzip.decompress(source.read_bytes()) if source.suffix == ".gz" else source.read_bytes()
            assert digest(raw) == cell["schedule_sha256"]
            configs[ident] = json.loads(raw)["config"]
            chosen[ident] = cell
    OUTPUT.mkdir(parents=True, exist_ok=True)
    protocol = read(ONE_PERCENT)
    b6 = audit_b6(configs["B6"], protocol)
    matches, a3 = audit_a3(configs, chosen["A3"])
    write_rows("B6_component_by_seed.csv", b6)
    write_rows("A3_fixed60_by_seed.csv", a3)
    campaign = read(ARCHIVE / "campaign.json")
    weights = {}
    for policy in campaign["policies"]:
        if int(policy["training_seed"]) == 1 and policy["family"] in ("proposed", "hem"):
            name = "full" if policy["family"] == "proposed" else "hem"
            weights[name] = signature(JMS.parent / policy["checkpoint"])
            assert weights[name]["sha256"] == protocol["checkpoints"][name] == policy["checkpoint_sha256"]
    assert len(weights) == 2
    payload = dict(inputs=[signature(f) for f in (ledger, ONE_PERCENT, PAIRED, ORIGINAL, ARCHIVE / "campaign.json",
                                                  ARCHIVE / "summary/rows.json")], weight_files=weights,
                   differences_from_A1_to_A6=matches,
                   B6_table2_selected={k: chosen["B6"][k] for k in ("g_A", "g_B", "f_A", "f_B", "schedule_sha256")},
                   B6_first_stop="Both stages use 1%. Three seed-3 controls restarted A with zero gap for equal time.",
                   A3_fixed60="Primal bound trace and SCIP console logs are archived. The exact event-time SCIP PDI was not recorded.")
    (OUTPUT / "audit.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("Validated 15 B6 paired-budget endpoints plus 15 first-stop witnesses and 21 A3 60-second records.")


if __name__ == "__main__":
    main()
