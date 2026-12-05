"""Foreground, resumable supervisor for the registered 45 one-hour ablations."""
import argparse
import gzip
import hashlib
import json
import math
import msvcrt
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager

import psutil


HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUTPUT = JMS / "results" / HERE.name
WORKER = HERE / "worker.py"
CASES = ("B6", "D6", "E6")
ARMS = ("full", "no_rerank", "no_spbs", "hem", "scip")
SEEDS = (1, 2, 3)
BUDGET = 3600
GIB = 1024 ** 3
RESERVE_GIB = 4.5
PEAK_GIB = {"B6": 1.35, "D6": 3.7, "E6": 1.5}
MAX_D6 = 3
SLOTS = 7
POLL = 5.0


def read(path, default=None):
    return json.loads(path.read_bytes()) if path.is_file() else default


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    os.replace(temporary, path)


@contextmanager
def locked(path, blocking=False):
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        except PermissionError as exc:
            raise BlockingIOError(f"Lock in use: {path}") from exc
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def enable(base, cases):
    path = base / "enabled_cases.json"
    with locked(base / "enable.lock", blocking=True):
        released = set(read(path, [])) | set(cases)
        save(path, [case for case in CASES if case in released])
        return released


def tasks():
    return {f"{case}__s{seed}__{arm}": (case, seed, arm)
            for seed in SEEDS for case in CASES for arm in ARMS}


def cell(base, key):
    return base / "cells" / key


def check_endpoint(base, key, identity):
    directory = cell(base, key)
    row = read(directory / "result.json")
    if row is None:
        return False
    case, seed, arm = identity
    if (row["case"], int(row["seed"]), row["arm"]) != identity:
        raise ValueError(f"{key}: stored endpoint has different case, seed or method")
    if not all(math.isfinite(float(row[f])) for f in ("f_A", "f_B")):
        raise ValueError(f"{key}: nonfinite endpoint objective")
    path = Path(row["schedule_path"])
    if not path.is_absolute():
        path = next((parent / path for parent in (directory, JMS) if (parent / path).is_file()), directory / path)
    data = path.read_bytes()
    digests = {hashlib.sha256(data).hexdigest()}
    if data.startswith(b"\x1f\x8b"):
        digests.add(hashlib.sha256(gzip.decompress(data)).hexdigest())
    if row["schedule_sha256"] not in digests:
        raise ValueError(f"{case}/s{seed}/{arm}: endpoint schedule hash mismatch")
    return True


def running(pid, birth):
    try:
        process = psutil.Process(pid)
        if abs(process.create_time() - birth) < .02 and process.is_running():
            return process
    except psutil.NoSuchProcess:
        pass
    return None


def recover_processes(base, all_tasks, recorded):
    """Also recover a child spawned just before its parent's registry write."""
    live = {key: row for key, row in recorded.items()
            if key in all_tasks and running(row["pid"], row["birth_s"])}
    for process in psutil.process_iter(("pid", "cmdline", "create_time"), ad_value=None):
        argv = process.info["cmdline"] or []
        if str(WORKER) not in argv or "--base" not in argv:
            continue
        try:
            options = {arg: argv[argv.index(arg)+1] for arg in ("--base", "--case", "--seed", "--arm")}
            if Path(options["--base"]).resolve() != base:
                continue
            key = f"{options['--case']}__s{options['--seed']}__{options['--arm']}"
            if key not in all_tasks:
                continue
            birth = process.info["create_time"]
            if key in live and live[key]["pid"] != process.pid:
                # Windows venv's redirector and the real Python interpreter can
                # expose identical argv. They constitute one worker process tree.
                existing = psutil.Process(live[key]["pid"])
                if any(parent.pid == existing.pid for parent in process.parents()):
                    continue
                if any(parent.pid == process.pid for parent in existing.parents()):
                    live[key].update(pid=process.pid, birth_s=birth)
                    continue
                raise RuntimeError(f"Two independent process trees own {key}")
            live.setdefault(key, dict(pid=process.pid, birth_s=birth, started_epoch_s=birth))
        except (IndexError, ValueError, psutil.NoSuchProcess):
            continue
    return live


def working_set(pid):
    try:
        process = psutil.Process(pid)
        total = 0
        for child in [process, *process.children(recursive=True)]:
            try:
                total += child.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return total / GIB
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return 0.


def admit(case, active_cases, spare, peaks):
    return (len(active_cases) < SLOTS and (case != "D6" or active_cases.count("D6") < MAX_D6)
            and peaks[case] <= spare)


def estimate(all_tasks, todo, active, measurements, peaks, capacity, now):
    """Simulate slot and memory release; active jobs need only their remaining time."""
    duration = {}
    for case in CASES:
        completed = [value for key, value in measurements.items() if all_tasks[key][0] == case]
        duration[case] = statistics.median(completed) if completed else BUDGET + 30
    currents = [(max(1., duration[all_tasks[k][0]] - (now-row["started_epoch_s"])), all_tasks[k][0])
                for k, row in active.items()]
    pending = [all_tasks[k][0] for k in todo if k not in active]
    # Allow a single isolated cell when other programs temporarily consume memory.
    capacity = max(capacity, max(peaks.values()))
    clock = 0.
    while currents or pending:
        occupied = [case for _, case in currents]
        spare = capacity - sum(peaks[case] for case in occupied)
        for case in pending[:]:
            if admit(case, occupied, spare, peaks):
                currents.append((clock + duration[case], case))
                occupied.append(case)
                spare -= peaks[case]
                pending.remove(case)
        if not currents:
            raise RuntimeError("No feasible simulated lane")
        clock = min(end for end, _ in currents)
        currents = [(end, case) for end, case in currents if end > clock + 1e-8]
    return clock


def launch(base, key, identity, attempt):
    case, seed, arm = identity
    directory = cell(base, key)
    directory.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-B", "-u", "-X", "utf8", str(WORKER),
            "--case", case, "--seed", str(seed), "--arm", arm, "--base", str(base)]
    env = os.environ.copy()
    env.update({name: "1" for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
                                      "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")})
    env["PYTHONHASHSEED"] = "0"
    env["CUDA_VISIBLE_DEVICES"] = ""
    with (directory / f"worker_attempt_{attempt:02d}.log").open("ab") as output:
        proc = subprocess.Popen(argv, cwd=JMS, env=env, stdout=output, stderr=subprocess.STDOUT,
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    born = psutil.Process(proc.pid).create_time()
    return dict(pid=proc.pid, birth_s=born, started_epoch_s=born, attempt=attempt)


def supervise(base):
    all_tasks = tasks()
    previous = read(base / "status.json", {})
    registry = base / "workers.json"
    active = recover_processes(base, all_tasks, read(registry, {}))
    save(registry, active)
    started = time.time()
    carried = previous.get("elapsed_s", 0.)
    if previous and active:
        carried += max(0., started - previous["updated_epoch_s"])
    measurements = previous.get("completed_wall_s", {})
    peaks = {case: max(PEAK_GIB[case], previous.get("estimated_peak_GiB", {}).get(case, 0.)) for case in CASES}
    done = {key for key, identity in all_tasks.items() if check_endpoint(base, key, identity)}
    attempts = read(base / "attempts.json", {})
    failures = {}
    failures_this_session = {}
    while True:
        now = time.time()
        enabled = set(read(base / "enabled_cases.json", []))
        for key, row in list(active.items()):
            if running(row["pid"], row["birth_s"]):
                continue
            del active[key]
            if check_endpoint(base, key, all_tasks[key]):
                done.add(key)
                measurements[key] = max(0., now - row["started_epoch_s"])
            else:
                failures_this_session[key] = failures_this_session.get(key, 0) + 1
                if failures_this_session[key] >= 2:
                    failures[key] = f"Worker exited twice without verified endpoint; see {cell(base,key)}"
            save(registry, active)
        free = psutil.virtual_memory().available / GIB
        usage = {key: working_set(row["pid"]) for key, row in active.items()}
        for key, gib in usage.items():
            case = all_tasks[key][0]
            peaks[case] = max(peaks[case], gib * 1.08)
        spare = free - RESERVE_GIB - sum(max(0., peaks[all_tasks[k][0]] - gib) for k, gib in usage.items())
        cases = [all_tasks[k][0] for k in active]
        pending = [k for k in all_tasks if k not in done and k not in failures]
        for key in pending:
            case = all_tasks[key][0]
            if key in active or case not in enabled or not admit(case, cases, spare, peaks):
                continue
            attempt = attempts.get(key, 0) + 1
            attempts[key] = attempt
            save(base / "attempts.json", attempts)
            active[key] = launch(base, key, all_tasks[key], attempt)
            save(registry, active)
            cases.append(case)
            spare -= peaks[case]
        eta = estimate(all_tasks, pending, active, measurements, peaks, free + sum(usage.values()) - RESERVE_GIB, now)
        elapsed = max(0., now - started + carried)
        stages = {key: read(cell(base, key) / "activity.json", {}).get("stage", "worker running") for key in active}
        state = dict(completed=len(done), total=len(all_tasks), failed=len(failures), failures=failures,
                     active=active, stages=stages, verified_keys=sorted(done), completed_wall_s=measurements,
                     enabled_cases=sorted(enabled), available_GiB=round(free, 2), estimated_peak_GiB=peaks,
                     thread_limit_per_worker=1, inference_device="CPU", max_workers=SLOTS, max_D6=MAX_D6,
                     remaining_s=eta, elapsed_s=elapsed, estimated_total_s=elapsed + eta, updated_epoch_s=now,
                     estimate_basis="Same-size completed wall time median; initially registered 3600 s + 30 s overhead. Simulated memory, CPU slots and D6 concurrency. Assumes remaining cases are available.")
        save(base / "status.json", state)
        print(f"{len(done)}/{len(all_tasks)} verified, {len(failures)} failed | active {', '.join(active) or '-'} | "
              f"RAM free {free:.1f} GiB | elapsed {elapsed/3600:.2f} h, total ~{(eta+elapsed)/3600:.2f} h, "
              f"remaining ~{eta/3600:.2f} h", flush=True)
        if not pending and not active:
            if failures:
                raise RuntimeError(failures)
            return
        time.sleep(POLL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=OUTPUT)
    parser.add_argument("--cases", choices=CASES, nargs="+", help="Mark these worker implementations ready and supervise.")
    parser.add_argument("--enable", choices=CASES, nargs="+", help="Enable additional implementations in an active campaign.")
    args = parser.parse_args()
    base = args.base.resolve()
    base.mkdir(parents=True, exist_ok=True)
    if args.enable:
        print("Enabled:", sorted(enable(base, args.enable)))
        return
    if args.cases or not (base / "enabled_cases.json").exists():
        enable(base, args.cases or ("B6",))
    try:
        with locked(base / "controller.lock"):
            supervise(base)
    except BlockingIOError as exc:
        if str(base / "controller.lock") not in str(exc):
            raise
        print("A foreground controller already owns this campaign. Status:", base / "status.json")


if __name__ == "__main__":
    main()
