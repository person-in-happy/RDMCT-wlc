"""Verify the native, directly counted B6/D6/E6 ablations for Table 3."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from statistics import mean, stdev
import sys
from tempfile import TemporaryDirectory

import publication as p
import stages


B6 = p.PAPER / "results/table3_b6_native_20261205"
ORIGINAL = p.PAPER / "results/matched_c_rules_20261203"
POLICIES = {
    "full": ("proposed", 23, True),
    "no_spbs": ("proposed", 23, True),
    "no_rerank": ("proposed_no_structure", 23, False),
    "hem": ("hem", 13, False),
}


def audit_calls(directory, method, state):
    """Reconcile every optimization attempt to its recorded time, model and calls."""
    receipts = []
    calls = 0
    wall = 0.
    allowance = state["identity"]["budget_s"]
    for number in range(1, state["attempt"] + 1):
        attempt = directory / f"attempt_{number:04d}"
        model = p.load(attempt / "model.json")
        policy = model["policy"]
        p.require(model["input"] == state["identity"] and policy["device"] == "CPU",
                  f"Model identity differs in {attempt}")
        if method == "scip":
            p.require(policy["method"] == "SCIP default", "Wrong default selector")
        else:
            p.require((policy["method"], policy["features"], policy["rerank"]) == POLICIES[method]
                      and p.digest(Path(policy["checkpoint"])) == policy["checkpoint_sha256"],
                      "Wrong learned selector or checkpoint")

        dispatch_path = attempt / "dispatch.json"
        receipt = p.load(dispatch_path)
        stats = attempt / "native_statistics.json"
        decisions = attempt / "cut_decisions.csv"
        p.require(p.digest(stats) == receipt["native_statistics_sha256"]
                  and p.digest(decisions) == receipt["cut_decisions_sha256"], "Selector receipt hash mismatch")
        native = p.load(stats)
        plugins = native.get("cutsel", {}).get("plugins", {})
        p.require(plugins == receipt["plugins"] and
                  ("cutsel" in native or receipt["processed_nodes"] == 0),
                  "Native selector statistics missing or inconsistent")
        direct = receipt["direct"]
        ordered = hashlib.sha256()
        logged = 0
        with decisions.open(encoding="utf8", newline="") as stream:
            for logged, event in enumerate(csv.DictReader(stream), start=1):
                p.require(int(event["call"]) == logged, "Discontinuous policy decision log")
                ordered.update(event["order_sha256"].encode("ascii"))
        p.require(ordered.hexdigest() == direct["ordered_decisions_sha256"], "Policy decision order mismatch")
        if method == "scip":
            p.require(logged == 0 and direct["calls"] is None and "manuscript_cutsel" not in plugins,
                      "Default selector was instrumented as a learned policy")
            count = sum(plugin["calls"] for plugin in plugins.values())
        else:
            count = plugins.get("manuscript_cutsel", {}).get("calls", 0)
            p.require(count == logged == direct["calls"] == direct["policy_telemetry"]["callback_calls"],
                      "Native, direct and logged callback counts differ")
        duration = receipt["optimization_wall_s"]
        p.require(isinstance(count, int) and count >= 0 and math.isfinite(duration) and duration >= 0,
                  "Invalid native time or call count")
        calls += count
        wall += duration
        model_hash = p.digest(attempt / "model.json")
        p.require(not receipts or model_hash == receipts[0]["model_sha256"],
                  "Model or frozen policy changed across restarts")
        receipts.append(dict(attempt=number, calls=count, dispatch_sha256=p.digest(dispatch_path),
                             model_sha256=model_hash))
    p.require(calls == state["calls"] and math.isclose(min(allowance, wall), state["used_s"],
                                                      rel_tol=0, abs_tol=1e-6),
              "Attempt receipts do not account for cumulative calls and charged time")
    return receipts


def audit():
    protocol_path = B6 / "protocol.json"
    protocol = p.load(protocol_path)
    registration = p.load(B6 / "native_b6_registration.json")
    implementation = {name: p.digest(p.HERE / name) for name in ("worker.py", "stages.py", "primary.py")}
    p.require(protocol == p.load(ORIGINAL / "protocol.json") and
              registration["frozen_protocol_sha256"] == p.digest(protocol_path) and
              protocol["scheme"] == "one-percent-paired-c" and float(protocol["full_cap_s"]) == p.FULL_CAP and
              protocol["worker_threads"] == 1 and protocol["source_sha256"] == implementation and
              protocol["worker_sha256"] == implementation["worker.py"], "Paired protocol or sources differ")
    saved = p.load(ORIGINAL / "publication/validation.json")["results_sha256"]
    inherited = registration["original_native_cells"]
    rows, missing, receipts = [], [], {}
    for case in p.CASES:
        cfg, lower = stages.case_config(case)
        root = B6 if case == "B6" else ORIGINAL
        for seed in p.SEEDS:
            reference = None
            for method in p.METHODS:
                key = (case, seed, method)
                name = p.cell(*key)
                folder = root / "cells" / name
                if not (folder / "result.json").is_file():
                    missing.append(name)
                    continue
                try:
                    p.require(method == "full" or reference is not None, "Missing matched reference")
                    row = p.verify_one(folder, key, protocol, reference, cfg, lower, stages)
                    result = p.load(folder / "result.json")
                    primary = p.load(folder / "primary/primary_state.json")
                    warm, charge, prep = stages.prepare(*key)
                    p.require(result["preparation"] == prep and row["preparation_s"] == charge and
                              primary["identity"]["config"] == prep["config_sha256"] and
                              primary["identity"]["warm"] == stages.fingerprint(warm) and
                              stages.read(folder / "primary/warm.json.gz") == warm,
                              "Warm start or preparation charge differs from the frozen input")
                    if case != "B6":
                        p.require(row["result_sha256"] == saved[name], "Retained endpoint changed")
                    elif name in inherited:
                        p.require(row["result_sha256"] == inherited[name]["files_sha256"]["result.json"],
                                  "Copied native endpoint differs from registration")
                    receipts[name] = audit_calls(folder / "primary", method, primary)
                except (KeyError, ValueError, OSError, TypeError, AssertionError) as exc:
                    raise ValueError(f"{name}: {exc}") from exc
                row.update(initial_f_A=prep["f_A"], initial_f_B=prep["f_B"],
                           initial_schedule_sha256=prep["schedule_sha256"],
                           physical_checks=result["replay"]["physical_checks"],
                           result_path=(folder / "result.json").relative_to(p.PAPER).as_posix())
                rows.append(row)
                if method == "full":
                    reference = row
                    if case == "B6":
                        p.require(reference["charged_s"] == registration["per_seed_control_cap_s"][str(seed)],
                                  f"Reference {name} no longer matches the registered control limit")
    return rows, missing, receipts


def summarize(rows):
    output = []
    for case in p.CASES:
        for method in p.METHODS:
            cells = [r for r in rows if (r["case"], r["method"]) == (case, method)]
            p.require([r["seed"] for r in cells] == list(p.SEEDS), "Incomplete seed group")
            item = dict(case=case, method=method, seeds=len(cells))
            for key in ("f_A", "f_B", "charged_s", "actual_cut_calls", "gap_A_ref_pct", "gap_B_ref_pct"):
                values = [r[key] for r in cells]
                item[key + "_mean"] = mean(values)
                if key in ("f_A", "f_B"):
                    item[key + "_sample_sd"] = stdev(values)
            output.append(item)
    return output


def publish(rows, receipts):
    encoded = {"by_seed.csv": p.csv_text(rows).encode(), "summary.csv": p.csv_text(summarize(rows)).encode()}
    certificate = dict(state="complete", expected=45, validated=len(rows), physical_replays=len(rows),
                       selector_counts_verified=len(receipts), global_reference_bounds=p.BOUNDS,
                       objective_tolerance=p.TOL_OBJECTIVE, time_tolerance_s=p.TOL_TIME,
                       protocol_sha256=p.digest(B6 / "protocol.json"),
                       registration_sha256=p.digest(B6 / "native_b6_registration.json"),
                       verifier_sha256=p.digest(Path(__file__)), replay_verifier_sha256=p.digest(p.HERE / "publication.py"),
                       results_sha256={p.cell(r["case"], r["seed"], r["method"]): r["result_sha256"] for r in rows},
                       selector_attempts=receipts,
                       artifacts_sha256={n: hashlib.sha256(v).hexdigest() for n, v in encoded.items()})
    encoded["validation.json"] = (json.dumps(certificate, sort_keys=True, indent=2) + "\n").encode()
    target = B6 / "publication"
    if target.exists():
        for name, value in encoded.items():
            p.require((target / name).read_bytes() == value, f"Existing publication differs: {target / name}")
        return
    with TemporaryDirectory(dir=B6, prefix=".counted_") as temp:
        draft = Path(temp) / "publication"
        draft.mkdir()
        for name, value in encoded.items():
            (draft / name).write_bytes(value)
        draft.rename(target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--partial", action="store_true", help="Report all available verified rows without publishing")
    group.add_argument("--publish", action="store_true", help="Write the two CSVs and certificate after all 45 pass")
    args = parser.parse_args()
    try:
        rows, missing, receipts = audit()
        report = dict(state="pending" if missing else "complete", validated=len(rows), expected=45, missing=missing)
        if args.partial:
            report["rows"] = rows
        if args.publish and not missing:
            publish(rows, receipts)
    except (KeyError, ValueError, OSError, TypeError, AssertionError) as exc:
        print(json.dumps(dict(state="invalid", error=str(exc)), ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 2 if missing and not args.partial else 0


if __name__ == "__main__":
    sys.exit(main())
