"""Prepare the B3 common start for the matched cut-selector rerun."""
import argparse
from dataclasses import asdict
import gzip
import hashlib
import json
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
ARCHIVE = JMS / "results/four_gap_ablation_20261123/inputs"
CONFIG = JMS / "results/review_d_cuts_20261105_r1/configs/n4_H3_mixed_dual.json"
OUTPUT = JMS / "results/fixed_cut_b3_20261201"


def read(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, sort_keys=True, allow_nan=False).encode()
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_bytes(gzip.compress(raw, mtime=0) if path.suffix == ".gz" else raw)
    temp.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def catalog(seed):
    raw = ARCHIVE / f"s{seed}/raw"
    source = read(raw / "primary.json")
    assert digest(raw / "schedule.json") == source["schedule_sha256"]
    assert digest(raw / "assignment.json.gz") == source["assignment_sha256"]
    return raw, source


def publish(folder, result, charged, provenance):
    schedule, sparse, _, replay, rows = result
    assert replay["valid"] and rows > 0
    assert json.dumps(schedule["config"], sort_keys=True) == json.dumps(read(CONFIG), sort_keys=True)
    write(folder / "schedule.json.gz", schedule)
    write(folder / "assignment.json.gz", sparse)
    write(folder / "verified.json", dict(charged_s=charged, provenance=provenance, original_rows=rows,
          schedule_sha256=digest(folder / "schedule.json.gz"), assignment_sha256=digest(folder / "assignment.json.gz"),
          configuration_sha256=digest(CONFIG)))


def get_input(ctx, prepared):
    folder = ctx.base / "inputs" / f"s{ctx.seed}" / ("prepared" if prepared else "raw")
    receipt = read(folder / "verified.json")
    assert receipt["configuration_sha256"] == digest(CONFIG)
    assert receipt["schedule_sha256"] == digest(folder / "schedule.json.gz")
    assert receipt["assignment_sha256"] == digest(folder / "assignment.json.gz")
    schedule = read(folder / "schedule.json.gz")
    assert json.dumps(schedule["config"], sort_keys=True) == json.dumps(asdict(ctx.cfg), sort_keys=True)
    return schedule, read(folder / "assignment.json.gz")["nonzero"], receipt["charged_s"], receipt


def prepare(base, seed):
    sys.path.insert(0, str(JMS / "experiments/manuscript_projection_20261120"))
    import cell
    sys.path.insert(0, str(cell.BACKENDS["D"]))
    from model import Config, Integrated
    from joint_algorithms import improve_skeleton
    sys.path.insert(0, str(JMS / "experiments/pareto_rl_dmct_20261119"))
    from witness import sparse_witness

    old, info = catalog(seed)
    target = read(CONFIG)
    cfg = Config(**target)
    loc = base / "inputs" / f"s{seed}"
    first = loc / "raw"
    prepared = loc / "prepared"
    if not (first / "verified.json").exists():
        historical = read(old / "schedule.json")
        differences = [k for k in target if target[k] != historical["config"][k]]
        assert differences == ["cleaning_interval"] and historical["config"]["cleaning_interval"] == 10
        historical["config"] = target
        witness = sparse_witness(cfg, historical)
        verified = cell.lift(cfg, witness, None, rebuild=True)
        assert verified and abs(verified[2]["cmax"] - 415) < 0.0002
        publish(first, verified, 0, dict(source=old.relative_to(JMS).as_posix(),
                archive_sha256=info["schedule_sha256"], initialization="common offline feasible schedule",
                original_config_change="H=10 to H=3; replayed on B3 original constraints"))
    if not (prepared / "verified.json").exists():
        prepared.mkdir(parents=True, exist_ok=True)
        previous = read(first / "assignment.json.gz")["nonzero"]
        start = time.monotonic()
        x = Integrated(cfg)
        try:
            cell.scip_settings(x.model, dict(n=4, seed=seed, seconds=60), prepared)
            full = {v.name: previous.get(v.name, 0) for v in x.model.getVars(transformed=False)}
            values, stages = improve_skeleton(x, full, 60)
        finally:
            x.model.freeProb()
        elapsed = time.monotonic() - start
        result = cell.lift(cfg, values, None, rebuild=True)
        assert result and result[2]["cmax"] <= 415.0002
        publish(prepared, result, elapsed, dict(seed=seed, optimizer="native five-level SPBS",
                preparation_limit_s=60, elapsed_including_model_build=elapsed, stages=stages,
                raw_sha256=digest(first / "schedule.json.gz")))
    return read(prepared / "verified.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=OUTPUT)
    parser.add_argument("--seed", type=int, choices=(1, 2, 3), required=True)
    args = parser.parse_args()
    receipt = prepare(args.base.resolve(), args.seed)
    print(f"B3 seed {args.seed}: verified raw and SPBS inputs, charged {receipt['charged_s']:.2f}s", flush=True)
