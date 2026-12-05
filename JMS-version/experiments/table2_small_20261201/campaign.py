"""Fill the 90 small Table 2 cells with certified archive replays or target-H solves."""
import argparse
import csv
import gzip
import io
import json
import msvcrt
import os
from pathlib import Path
import statistics
import sys
import threading
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path.insert(0, str(JMS / "tools"))
import verify_table2_large_rows as v
from audit_large import audit_structure
from bounds import lock_bound

GRID = JMS / "results/square_grid_20261125/threshold_cells.csv"
WARM = JMS / "results/mixed_controls_20261122/grid_2x2/inputs/2/prepared"
OUT = JMS / "results/table2_small_20261201"
LEVELS = {"10pct": .1, "1pct": .01, "0p01pct": .0001}
CASES = {
    "D_n2_4x1_scenario1": (2, "4x1", [3, 10]),
    "D_n2_mixed_scenario3": (2, "mixed", [3, 10]),
    "pure": (4, "4x1", [3]),
    "D_n4_pure_2x2": (4, "2x2", [3]),
    "mixed": (4, "mixed", [3]),
    "D_n8_pure_4x1": (8, "4x1", [3]),
    "D_n2_pure_2x2": (2, "2x2", [3, 10]),
}


def load(path):
    raw = path.read_bytes()
    return json.loads(gzip.decompress(raw) if path.suffix == ".gz" else raw)


def sha(path):
    return v.digest(path.read_bytes())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def write_json(path, data):
    v.write(path, v.packed(data))


def verify_hash(path, expected):
    require(sha(path) == expected, f"Checksum mismatch at {path}")


def rel(path):
    return path.relative_to(JMS).as_posix()


def target(schedule, h):
    cfg = dict(schedule["config"], cleaning_interval=h)
    require(cfg["max_pairs"] == cfg["max_cycles"] == 0, "Original model must be unrestricted")
    return dict(schedule, config=cfg)


def replay(out, data, assignment_path, contract):
    raw = v.packed(data)
    key = v.digest(raw)
    val_hash = sha(assignment_path)
    folder = out / "replays" / key / val_hash
    receipt = folder / "receipt.json"
    packed_schedule = folder / "schedule.json.gz"
    if receipt.exists():
        record = load(receipt)
        require(record["contract"] == contract and record["valid"] and
                v.digest(gzip.decompress(packed_schedule.read_bytes())) == key, "Stale replay")
        return record
    # Use the original integer assignments including slot/order choices. Reconstruct
    # the target-H quadratic epigraph from the target schedule inside v.check.
    assignment = v.quadratic.cell.values(assignment_path)
    with patch.object(v, "sparse_witness", lambda cfg, sched: assignment):
        audit, _ = v.check(data, v.Config(**data["config"]))
    record = dict(**audit, contract=contract, valid=True, schedule_sha256=key,
                  schedule_path=rel(packed_schedule), assignment_sha256=val_hash,
                  assignment_source=rel(assignment_path))
    v.write(packed_schedule, gzip.compress(raw, compresslevel=3, mtime=0))
    write_json(receipt, record)
    return record


def ratio(upper, lower):
    require(lower <= upper + 2e-4, "Lower bound exceeds feasible value")
    if abs(upper - lower) < 1e-7:
        return 0.
    require(lower > 0, "Nonpositive denominator for a nonzero gap")
    return max(0., (upper-lower)/lower)


def checked_cell(out, row, h, contract):
    path = JMS / row["cell"]
    old = load(path)
    source = old["config"]
    a_path, a_values = JMS / source["A"], JMS / source["values"]
    b_path, proof = JMS / old["schedule"], JMS / old["proof"]
    verify_hash(a_path, row["primary_schedule_sha256"])
    verify_hash(a_path, source["A_sha256"])
    verify_hash(a_values, source["assignment_sha256"])
    verify_hash(b_path, old["schedule_sha256"])
    verify_hash(b_path, row["schedule_sha256"])
    verify_hash(proof, old["certificate_sha256"])
    verify_hash(Path(v.quadratic.__file__), old["solver"])
    verify_hash(HERE.parent/"square_residence_20261125/score.py", old["score"])
    p = load(proof)
    require(p["replay"]["valid"] and p["replayed_rows"] == p["original_rows"] > 0,
            "Original fixed-structure schedule did not pass replay")
    require(p["parents"][0]["schedule_sha256"] == source["A_sha256"] and
            p["parents"][0]["assignment_sha256"] == source["assignment_sha256"],
            "Fixed-structure search used a different stage A input")
    b_values = proof.parent / "assignment.json.gz"
    verify_hash(b_values, p["files"]["assignment.json.gz"])
    a0, b0 = load(a_path), load(b_path)
    require(a0["config"] == b0["config"], "A and B source configurations differ")
    a, b = target(a0, h), target(b0, h)
    aa, bb = replay(out, a, a_values, contract), replay(out, b, b_values, contract)
    structure = audit_structure(a, b)
    config = v.Config(**a["config"])
    old_h = a0["config"]["cleaning_interval"]
    if old_h >= h:
        # A target-H trajectory is also a feasible old-H trajectory: every mandatory
        # cleaning still qualifies as an optional one. Original P,Q do not depend on H.
        alower = float(row["A_lower"])
        amethod = "archive lower bound on relaxed cleaning constraint"
    else:
        # For 2-wafer pure 4x1 and mixed instances the aligner/upper-lock bound
        # is 324 independently of the number of cleanings or their threshold.
        alower = float(lock_bound(config)["lower"])
        amethod = "target-instance ordered inlet and product-return lower bound"
    cleans = sum(c["mode"] == "clean" for c in a["cycles"])
    constant = (h - old_h) * cleans
    require(abs(bb["physical"]["f_B"] - float(row["f_B"]) - constant) < 2e-4,
            "Fixed-handoff cleaning deficit shift disagrees with replay")
    blower = float(old["B_lower"]) + constant
    return finish(row, h, aa, bb, alower, blower, amethod, "certified fixed-structure replay",
                  dict(source_cell=rel(path), source_cell_sha256=sha(path),
                       source_H=old_h, source_A_lower=float(row["A_lower"]),
                       source_B_lower=float(old["B_lower"]), cleaning_shift=constant,
                       source_certificate=rel(proof), source_certificate_sha256=sha(proof),
                       target_structure=structure))


def native_cell(out, row, h, contract):
    # Same common SPBS initial schedule and one-worker CP engine as the historical
    # two-wafer 2x2 grid. Every A threshold starts independently from this input.
    sys.path.insert(0, str(HERE.parent / "mixed_controls_20261122"))
    from scale import first, store_primary
    src = out / "native" / f"H{h}" / "common"
    if not (src / "primary.json").exists():
        orig = load(WARM / "primary.json")
        verify_hash(WARM / "schedule.json", orig["schedule_sha256"])
        verify_hash(WARM / "assignment.json.gz", orig["assignment_sha256"])
        warm = target(load(WARM / "schedule.json"), h)
        values = v.quadratic.cell.values(WARM / "assignment.json.gz")
        checked = v.quadratic.cell.certify_start(v.Config(**warm["config"]), warm, values)
        store_primary(src, checked, dict(status="target-H checked common SPBS start",
                      source=rel(WARM), source_assignment_sha256=orig["assignment_sha256"]))
    af = src.parent / row["gA"] / "A"
    if not (af / "primary.json").exists():
        first(src, af, 2, 1, "default", "cp", None, LEVELS[row["gA"]], True)
    ar = load(af / "primary.json")
    verify_hash(af / "schedule.json", ar["schedule_sha256"])
    verify_hash(af / "assignment.json.gz", ar["assignment_sha256"])
    require(ar["record"]["gate"] and ar["replay"]["valid"], "Unverified CP primary result")
    bf = af.parent / row["gB"]
    if not (bf / "result.json").exists():
        v.quadratic.run("fixed", af, bf, seed=1, gap=LEVELS[row["gB"]], backend="D")
    br = load(bf / "result.json")
    require(br["eligible"] and br["replay"]["valid"] and br["parents"][0]["schedule_sha256"] ==
            ar["schedule_sha256"], "Native fixed-structure stage missed target or has wrong handoff")
    for name, digest in br["files"].items():
        verify_hash(bf / name, digest)
    a, b = load(af / "schedule.json"), load(bf / "schedule.json")
    require(a["config"]["cleaning_interval"] == h, "Native solve used a different H")
    aa = replay(out, a, af / "assignment.json.gz", contract)
    bb = replay(out, b, bf / "assignment.json.gz", contract)
    return finish(row, h, aa, bb, ar["record"]["lower"], br["record"]["lower"],
                  "native single-worker CP-SAT", "native fixed-structure quadratic SCIP",
                  dict(primary_record=rel(af / "primary.json"), primary_sha256=sha(af / "primary.json"),
                       secondary_record=rel(bf / "result.json"), secondary_sha256=sha(bf / "result.json"),
                       common_start_sha256=sha(src / "schedule.json"), target_structure=audit_structure(a, b)))


def finish(row, h, a, b, alower, blower, amethod, bmethod, proof):
    n, recipe, _ = CASES[row["case"]]
    ga, gb = LEVELS[row["gA"]], LEVELS[row["gB"]]
    ag = ratio(a["physical"]["f_A"], alower)
    bg = ratio(b["physical"]["f_B"], blower)
    require(ag <= ga + 1e-8 and bg <= gb + 1e-8, f"Threshold missed at {row['case']}, {h}, {ga}, {gb}")
    return dict(n=n, H=h, recipe=recipe, g_A=ga, g_B=gb, f_A=b["physical"]["f_A"],
                f_B=b["physical"]["f_B"], handoff_f_A=a["physical"]["f_A"],
                primary_lower=alower, secondary_lower=blower, primary_status="gap_met",
                secondary_status="gap_met", actual_A_gap=ag, actual_B_gap=bg, seed=1,
                primary_method=amethod, secondary_method=bmethod,
                handoff_sha256=a["schedule_sha256"], schedule_sha256=b["schedule_sha256"],
                schedule_path=b["schedule_path"], proof=proof)


def run(out, stop):
    rows = list(csv.DictReader(GRID.open(encoding="utf-8-sig")))
    jobs = [(r, h) for case, (_, _, hs) in CASES.items() for h in hs for r in rows if r["case"] == case]
    require(len(jobs) == 90, "Unexpected coverage of small-batch archive")
    full_sources = v.sources()
    for path in (Path(__file__), HERE.parent/"mixed_controls_20261122/scale.py",
                 HERE.parent/"mixed_controls_20261122/controls.py",
                 HERE.parent/"manuscript_projection_20261120/cell.py",
                 HERE.parent/"sublevel_bounds_20261120/bounds.py",
                 HERE.parent/"manuscript_projection_20261120/protocol.py",
                 WARM/"primary.json", GRID):
        full_sources[rel(path)] = sha(path)
    protocol = dict(sources=full_sources, cases=CASES, workers=1, seed=1,
                    thresholds=LEVELS, candidate_limits="unrestricted", preparation=rel(WARM),
                    recovery="atomic cell and A/B stage receipts; CP resumes its saved valid lower bound; unlimited-time native stages restart from the checked start",
                    archive_policy="same-column certified transfer, changing only H; unrestricted original-row and physical replay of handoff and endpoint",
                    versions=dict(ortools=__import__("ortools").__version__,
                                  pyscipopt=__import__("pyscipopt").__version__))
    stamp = v.digest(v.packed(protocol))
    out.mkdir(parents=True, exist_ok=True)
    with (out/"controller.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("Small-grid controller is already running.", flush=True)
            return
        if (out/"protocol.json").exists():
            require(v.digest(v.packed(load(out/"protocol.json"))) == stamp, "Incompatible campaign")
        write_json(out/"protocol.json", protocol)
        state = {"name":"reading receipts", "times":[], "native":[], "completed":0, "failed":0,
                 "todo_cert":0, "todo_native":0}
        start = time.monotonic()
        last = load(out/"status.json") if (out/"status.json").exists() else {}
        base_seconds = last.get("elapsed_s", 0.)
        def status():
            elapsed = time.monotonic() - start + base_seconds
            cert = statistics.median(state["times"]) if state["times"] else .6
            native = statistics.mean(state["native"]) if state["native"] else 12.
            eta = state["todo_cert"]*cert + state["todo_native"]*native
            data = dict(completed=state["completed"], failed=state["failed"], total=len(jobs),
                        current=state["name"], elapsed_s=elapsed, estimated_total_s=elapsed + eta,
                        estimated_remaining_s=eta, eta_basis="serial; current per-method cell times, otherwise 0.6 s full-row replay and 12 s per native cell (historical 2-wafer CP 9.16 s plus replay)")
            write_json(out/"status.json", data)
            print(f"{data['completed']}/90 | failed {data['failed']} | {data['current']} | elapsed {elapsed:.0f}s | total ~{elapsed + eta:.0f}s | ETA ~{eta:.0f}s", flush=True)
        results, tasks = [], []
        for row, h in jobs:
            n, recipe, _ = CASES[row["case"]]
            kind = "native" if n == 2 and recipe == "2x2" else "cert"
            name = f"n{n}_H{h}_{recipe}/{row['gA']}_{row['gB']}"
            dest = out/"cells"/(name+".json")
            if dest.exists():
                old = load(dest)
                require(old["contract"] == stamp, "Incompatible saved cell")
                item = old["data"]
                for key in ("handoff_sha256", "schedule_sha256"):
                    require(any((out/"replays"/item[key]).glob("*/receipt.json")), "Missing saved endpoint")
                verify_hash(dest, (dest.with_suffix(".sha256")).read_text().strip())
                results.append(item)
            else:
                state["todo_"+kind] += 1
                tasks.append((row, h, kind, name, dest))
        state["completed"] = len(results)
        status()
        finished = threading.Event()
        def heartbeat():
            while not finished.wait(8):
                status()
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            for count,(row, h, kind, name, dest) in enumerate(tasks, 1):
                state["name"] = name
                t = time.monotonic()
                item = (native_cell if kind == "native" else checked_cell)(out, row, h, stamp)
                item["evidence"] = rel(dest)
                packed = v.packed(dict(contract=stamp, data=item))
                v.write(dest.with_suffix(".sha256"), v.digest(packed).encode())
                v.write(dest, packed)
                results.append(item)
                state["todo_"+kind] -= 1
                state["native" if kind == "native" else "times"].append(time.monotonic()-t)
                state["completed"] += 1
                if stop and count == stop:
                    state["name"] = "stopped at a committed cell"
                    return
            stream = io.StringIO(newline="")
            writer = csv.DictWriter(stream, fieldnames=[key for key in results[0] if key != "proof"],
                                    extrasaction="ignore")
            writer.writeheader()
            writer.writerows(results)
            v.write(out/"threshold_cells.csv", stream.getvalue().encode("utf-8-sig"))
            state["name"] = "complete"
        except Exception:
            state["failed"] += 1
            raise
        finally:
            finished.set()
            thread.join()
            status()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--stop-after", type=int, help="End after this many newly verified cells")
    args = p.parse_args()
    run(args.out.resolve(), args.stop_after)
