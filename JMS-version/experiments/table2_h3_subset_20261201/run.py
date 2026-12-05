"""Five front-first H=3 cases whose frozen H=10 schedules fail the target cleaning rule."""
import argparse
import csv
import msvcrt
import statistics
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results" / HERE.name
sys.path.insert(0, str(HERE.parent / "table2_h3_large_20261201"))
import run as engine
from large_endpoints import Config
import large_bounds

CASES = {(8, "2x2"): "D_n8_pure_2x2", (8, "mixed"): "D_n8_H10_mixed_dual",
         (16, "4x1"): "D_n16_pure_4x1", (16, "2x2"): "D_n16_pure_2x2",
         (16, "mixed"): "D_n16_H10_mixed_dual"}
SOURCE = JMS / "results/square_grid_20261125/threshold_cells.csv"
with SOURCE.open(encoding="utf-8-sig", newline="") as stream:
    grid = list(csv.DictReader(stream))


def original_rows(n, recipe):
    rows = [r for r in grid if r["case"] == CASES[n, recipe]]
    if len(rows) != 9:
        raise ValueError(f"Expected nine original grid rows for {n}/{recipe}")
    return rows


def target_config(n, recipe):
    parent = original_rows(n, recipe)[0]
    path = JMS / parent["schedule_path"]
    if engine.sha(path.read_bytes()) != parent["schedule_sha256"]:
        raise ValueError(f"Changed archived schedule: {path}")
    cfg = Config(**engine.read(path)["config"])
    if cfg.cleaning_interval != 10 or cfg.max_cycles or cfg.max_pairs:
        raise ValueError("Expected unrestricted H=10 baseline")
    return replace(cfg, cleaning_interval=3)


def contract():
    result = engine.contract(False)
    result.update(cases=list(CASES), slots=2, baseline_grid=engine.sha(SOURCE.read_bytes()),
                  additional_lower="Unrestricted H=10 is a relaxation: every H=3 cleaning is admissible as an early clean under H=10.")
    result["sources"][Path(__file__).relative_to(JMS).as_posix()] = engine.sha(Path(__file__).read_bytes())
    return result


def work(base, n, recipe, smoke=False, pause=False):
    original_bound = large_bounds.bounds
    def bound(full, chain, threshold):
        result = dict(original_bound(full, chain, threshold))
        old_lower = max(float(r["A_lower"]) for r in original_rows(n, recipe))
        result.update(capacity_lower=result["lower"], relaxed_H10_lower=old_lower,
                      lower=max(old_lower, result["lower"]))
        return result
    large_bounds.bounds = bound
    try:
        engine.worker(base, n, recipe, smoke, pause)
    finally:
        large_bounds.bounds = original_bound


def supervise(base, tasks, smoke):
    base.mkdir(parents=True, exist_ok=True)
    lock = (base/"controller.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print("This controller is already running.", flush=True)
        return
    proto = contract()
    proto.update(cases=tasks, smoke=smoke)
    path = base / "protocol.json"
    if path.exists() and engine.packed(engine.read(path)) != engine.packed(proto):
        raise ValueError("Frozen input changed")
    engine.save(path, proto)
    progress = base / "status.json"
    carried = engine.read(progress)["elapsed_s"] if progress.exists() else 0.
    started = time.monotonic()
    children = {}
    while True:
        active, pending, done, failed, durations = {}, [], [], {}, []
        for n, recipe in tasks:
            key = f"n{n}_{recipe}"
            folder = base/key
            launch = folder/"launch.json"
            last = engine.read(launch) if launch.exists() else {}
            if engine.check_receipt(folder):
                done.append(key)
                if last:
                    durations.append(max(1., (folder/"done.json").stat().st_mtime-last["started"]))
            elif engine.live(last):
                active[key] = last
            elif key in children and children[key].poll() not in (0, None):
                failed[key] = children[key].returncode
            else:
                pending.append((n, recipe))
        for n, recipe in pending:
            if failed or len(active) >= 2 or psutil.virtual_memory().available < 3.5*1024**3:
                break
            key = f"n{n}_{recipe}"
            folder = base/key
            folder.mkdir(exist_ok=True)
            cmd = [sys.executable, "-B", "-u", "-X", "utf8", str(Path(__file__).resolve()), "--worker", str(n), recipe]
            if smoke:
                cmd.append("--smoke")
            with (folder/"console.log").open("ab") as log:
                child = subprocess.Popen(cmd, stdout=log, stderr=log)
            children[key] = child
            info = dict(pid=child.pid, created=psutil.Process(child.pid).create_time(), started=time.time())
            engine.save(folder/"launch.json", info)
            active[key] = info
        estimate = statistics.median(durations) if durations else 20.
        elapsed = carried + time.monotonic()-started
        queue = [max(1., estimate - (time.time()-p["started"])) for p in active.values()]
        queue += [0.]*(2-len(queue))
        for _ in range(len(tasks)-len(done)-len(active)):
            slot = queue.index(min(queue))
            queue[slot] += estimate
        stages = {}
        for key in active:
            path = base/key/"activity.json"
            stages[key] = engine.read(path)["stage"] if path.exists() else "starting"
        left = max(queue)
        status = dict(completed=len(done), expected=len(tasks), failed=failed, active=stages, elapsed_s=elapsed,
                      remaining_s=left, estimated_total_s=elapsed+left, concurrency=2, threads_per_worker=1,
                      estimate_basis="Median completed case duration; before first completion, rough 20s/case from the larger historical portfolio, two concurrent workers.")
        engine.save(progress, status)
        print(f"{len(done)}/{len(tasks)} | failures {len(failed)} | {stages} | elapsed {elapsed:.0f}s | total ~{elapsed+left:.0f}s | ETA {left:.0f}s", flush=True)
        if failed:
            raise RuntimeError(f"See worker logs: {failed}")
        if len(done)==len(tasks):
            break
        time.sleep(2)
    engine.validate(base)
    status.update(verified=True, elapsed_s=carried+time.monotonic()-started)
    status["estimated_total_s"] = status["elapsed_s"]
    engine.save(progress, status)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--worker", nargs=2)
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--pause", action="store_true", help="Isolated smoke only: interrupt after first archived beam")
    args = p.parse_args()
    engine.make_config = target_config
    base = OUT/"recovery_test" if args.smoke else OUT
    tasks = [(8, "2x2")] if args.smoke else list(CASES)
    if args.pause:
        if not args.smoke or not args.worker:
            p.error("Use --pause only with --smoke --worker")
        base.mkdir(parents=True, exist_ok=True)
        engine.save(base/"protocol.json", contract() | {"cases":tasks, "smoke":True})
    if args.worker:
        work(base, int(args.worker[0]), args.worker[1], args.smoke, args.pause)
    else:
        supervise(base, tasks, args.smoke)
