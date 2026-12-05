"""Schedule the reference run and four matched-time controls for each case and seed."""

import argparse
from contextlib import contextmanager
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

import psutil


HERE = Path(__file__).resolve().parent
PAPER = HERE.parents[1]
WORKER = HERE / "worker.py"
CASES = ("B6", "D6", "E6")
METHODS = ("full", "no_rerank", "no_spbs", "hem", "scip")
# Native solver high-water estimates from the earlier B6/D6 campaign. E6 runs alone.
NATIVE_PEAK_GIB = {"B6": 1.65, "D6": 3.7}


def read(path):
    return json.loads(path.read_bytes())


def write(path, data):
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", "utf-8")
    for attempt in range(12):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(.1)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def immutable(path, data):
    if path.exists():
        if read(path) != data:
            raise ValueError(f"Incompatible campaign or pairing in {path}. Use a separate output directory.")
    else:
        write(path, data)


@contextmanager
def controller_lock(path):
    with path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def cell_id(case, seed, method):
    return f"{case}__s{seed}__{method}"


def reference_key(key):
    return (key[0], key[1], "full")


def cap_string(cap):
    return "inf" if math.isinf(cap) else repr(float(cap))


def worker_command(key, folder, cap):
    case, seed, method = key
    return [sys.executable, "-B", "-u", "-X", "utf8", str(WORKER), "--case", case,
            "--seed", str(seed), "--method", method, "--output", str(folder), "--cap", cap_string(cap)]


def active_processes(cells):
    """Identify independently surviving workers, including Windows virtualenv launcher children."""
    paths = {os.path.normcase(str(folder)): key for key, folder in cells.items()}
    result = {}
    others = {}
    for proc in psutil.process_iter(["cmdline", "create_time"]):
        try:
            args = proc.info["cmdline"] or []
            if "--output" not in args or not any(os.path.normcase(a) == os.path.normcase(str(WORKER)) for a in args):
                continue
            folder = os.path.normcase(args[args.index("--output") + 1])
            key = paths.get(folder)
            if key is not None:
                result[key] = proc.pid
            else:
                others[folder] = (args[args.index("--case") + 1], int(args[args.index("--seed") + 1]),
                                  args[args.index("--method") + 1])
        except (IndexError, ValueError, psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return result, others


def history():
    prior = {}
    fixed = PAPER / "results/fixed_ablation_bde_r2_20261201/publication/by_seed.csv"
    if fixed.is_file():
        with fixed.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                prior[(row["case"], int(row["seed"]), row["method"])] = float(row["charged_s"])
    earlier = PAPER / "results/table2_downstream_20261201/legacy_table3/B6_component_by_seed.csv"
    if earlier.is_file():
        with earlier.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                arm = "scip" if row["method"] == "scip_default" else row["method"]
                prior[("B6", int(row["seed"]), arm)] = float(row["first_stop_s"])
    return prior


def capacity(key, active, jobs, large_jobs):
    if len(active) >= jobs or any(k[0] == "E6" for k in active):
        return False
    if key[0] == "E6":
        return not active
    return key[0] != "D6" or sum(k[0] == "D6" for k in active) < large_jobs


def memory_ready(key, active, reserve):
    available = psutil.virtual_memory().available / 1024**3
    growing = 0.
    for running_key, pid in active.items():
        try:
            process = psutil.Process(pid)
            rss = sum(p.memory_info().rss for p in [process, *process.children(recursive=True)]) / 1024**3
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            rss = 0.
        growing += max(0., NATIVE_PEAK_GIB.get(running_key[0], 0.) - rss)
    return available >= reserve + growing + NATIVE_PEAK_GIB.get(key[0], 0.)


def remaining_wall(keys, complete, active, charges, full_cap, prior, jobs, large_jobs):
    """Simulate the reference dependencies, queue and memory-related concurrency limits."""
    estimates = {}
    for key in keys:
        if key in complete:
            continue
        ref = reference_key(key)
        comparable = [seconds for k,seconds in complete.items() if k[0] == key[0] and k[2] == key[2]]
        mean = sum(comparable)/len(comparable) if comparable else None
        if key[2] != "full" and ref in complete:
            cap = complete[ref]
            fractions = [seconds/complete[reference_key(k)] for k,seconds in complete.items()
                         if k[0] == key[0] and k[2] == key[2] and reference_key(k) in complete
                         and complete[reference_key(k)] > 0]
            estimated = min(cap, cap*sum(fractions)/len(fractions) if fractions else prior.get(key, cap))
        else:
            cap = full_cap
            historical = mean if mean is not None else prior.get(key, prior.get(ref))
            if historical is None and not math.isfinite(cap):
                return None
            estimated = min(cap, historical if historical is not None else cap)
        spent = charges.get(key, 0.)
        if spent >= estimated:
            estimated = min(cap, spent * 1.25 + 30.)
        # Budget expiry can precede model teardown and endpoint verification.
        estimates[key] = max(1., estimated - spent) + 5.
    now = 0.
    done = set(complete)
    running = {k: estimates[k] for k in active if k in estimates}
    pending = [k for k in keys if k in estimates and k not in running]
    while pending or running:
        for key in pending[:]:
            if key[2] != "full" and reference_key(key) not in done:
                continue
            if capacity(key, running, jobs, large_jobs):
                running[key] = now + estimates[key]
                pending.remove(key)
        if not running:
            return None
        now = min(running.values())
        for key in list(running):
            if running[key] <= now:
                del running[key]
                done.add(key)
    return now


def clock_text(seconds):
    if seconds is None:
        return "unknown"
    hours, remainder = divmod(max(0, int(seconds)), 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def monitor(args, root):
    if not WORKER.is_file():
        raise FileNotFoundError(WORKER)
    worker_hash = digest(WORKER)
    sources = {name: digest(HERE / name) for name in ("worker.py", "primary.py", "stages.py")}
    protocol = dict(scheme="one-percent-paired-c", worker_sha256=worker_hash,
                    source_sha256=sources,
                    full_cap_s=cap_string(args.full_cap), controlling_time="validated full charged_s",
                    worker_threads=1)
    immutable(root / "protocol.json", protocol)
    selected = [m for m in METHODS if m in args.methods or m == "full"]
    keys = [(c, s, m) for c in CASES if c in args.cases for s in sorted(set(args.seeds)) for m in selected]
    # Start reference clocks early, letting a D6 reference share slots with the smaller B6 runs.
    priority = {"D6":0, "B6":1, "E6":2}
    keys.sort(key=lambda key: (key[2] != "full", key[1], priority[key[0]], METHODS.index(key[2])))
    cells = {k: root / "cells" / cell_id(*k) for k in keys}
    for folder in cells.values():
        folder.mkdir(parents=True, exist_ok=True)
    tries = {}
    children = {}
    complete = {}
    failures = {}
    previously_active = set()
    historical = history()
    old_status = root / "status.json"
    previous = read(old_status) if old_status.is_file() else {}
    start = time.time()
    elapsed_before = float(previous.get("controller_elapsed_s", 0.))
    first_start = previous.get("first_start_epoch_s", start)
    last_print = None
    last_print_time = 0.
    while True:
        active, external = active_processes(cells)
        for key, child in list(children.items()):
            if child.poll() is None:
                active.setdefault(key, child.pid)
            else:
                del children[key]
        charges, phases = {}, {}
        for key, folder in cells.items():
            request = folder / "request.json"
            endpoint = folder / "result.json"
            if key not in complete and endpoint.is_file():
                if not request.exists():
                    raise ValueError(f"Missing pairing record for {endpoint}")
                result = read(endpoint)
                used = float(result["charged_s"])
                paired = read(request)
                ref = reference_key(key)
                expected_limit = args.full_cap if key == ref else complete.get(ref)
                if expected_limit is None:
                    raise ValueError(f"Control exists without its validated full reference: {endpoint}")
                limit = float(paired["cap_s"])
                expected_ref = None if key == ref else digest(cells[ref] / "result.json")
                if ((paired["case"], paired["seed"], paired["method"]) != key or limit != expected_limit or
                        paired["worker_sha256"] != worker_hash or paired["full_result_sha256"] != expected_ref):
                    raise ValueError(f"Reference, cap or protocol mismatch: {endpoint}")
                if result.get("valid") is not True or not math.isfinite(used) or used < 0 or used > limit + 1e-5:
                    raise ValueError(f"Invalid endpoint or time in {endpoint}")
                schedule = folder / "schedule.json.gz"
                if ((result["case"], result["seed"], result["method"]) != key or
                        result["source_sha256"] != sources or result.get("reference_sha256") != expected_ref or
                        result["schedule_sha256"] != digest(schedule) or result["replay"]["valid"] is not True):
                    raise ValueError(f"Endpoint, replay or source fingerprint mismatch: {endpoint}")
                complete[key] = used
                failures.pop(key, None)
            if key in complete:
                continue
            if key in previously_active and key not in active:
                failures[key] = f"Worker exited without a validated endpoint. See {folder / 'worker.log'}"
            live = folder / "live.json"
            if live.is_file():
                state = read(live)
                phases[key] = str(state.get("phase", state.get("stage", "working")))
                for field in ("charged_s", "elapsed_s", "elapsed", "charged_solver_s"):
                    if field in state and isinstance(state[field], (float, int)) and math.isfinite(state[field]):
                        charges[key] = max(0., float(state[field]))
                        break
        if keyset := (set(complete) & set(active)):
            # The worker may still be flushing its last log line after publishing.
            for key in keyset:
                active.pop(key, None)
        memory_wait = False
        for key in keys:
            if key in complete or key in active or (key in failures and tries.get(key, 0) >= args.max_attempts):
                continue
            ref = reference_key(key)
            if key[2] != "full" and ref not in complete:
                continue
            if not capacity(key, [*active,*external.values()], args.jobs, args.large_jobs):
                continue
            if not memory_ready(key, active, args.min_free_gb):
                memory_wait = True
                continue
            folder = cells[key]
            cap = args.full_cap if key == ref else complete[ref]
            request_data = dict(case=key[0], seed=key[1], method=key[2], cap_s=cap_string(cap),
                                worker_sha256=worker_hash,
                                full_result_sha256=None if key == ref else digest(cells[ref] / "result.json"))
            immutable(folder / "request.json", request_data)
            env = os.environ.copy()
            env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", NUMEXPR_NUM_THREADS="1")
            cmd = worker_command(key, folder, cap)
            with (folder / "worker.log").open("ab") as log:
                child = subprocess.Popen(cmd, cwd=HERE, stdout=log, stderr=subprocess.STDOUT, env=env)
            children[key] = child
            active[key] = child.pid
            tries[key] = tries.get(key, 0) + 1
            failures.pop(key, None)
        previously_active = set(active)
        permanent = {k for k in failures if tries.get(k, 0) >= args.max_attempts}
        blocked = {k for k in keys if k[2] != "full" and reference_key(k) in permanent}
        elapsed = elapsed_before + time.time() - start
        eta = remaining_wall(keys, complete, active, charges, args.full_cap, historical, args.jobs, args.large_jobs)
        available = psutil.virtual_memory().available / 1024**3
        state = "complete" if len(complete) == len(keys) else "running"
        if len(complete) + len(permanent | blocked) == len(keys) and permanent:
            state, eta = "failed", None
        elif not active and state == "running":
            if memory_wait:
                state, eta = "waiting_for_memory", None
            elif external:
                state, eta = "waiting_for_other_workers", None
        info = dict(state=state, first_start_epoch_s=first_start, updated_epoch_s=time.time(),
                    controller_elapsed_s=elapsed, calendar_elapsed_s=time.time()-first_start,
                    estimated_remaining_wall_s=eta, estimated_total_wall_s=None if eta is None else elapsed+eta,
                    estimated_basis="Same-case same-method current finish times and paired budget utilization when available. "
                                    "Otherwise same-seed observed B6 1% times; older D6/E6 3600-s runs are planning proxies, "
                                    "not predicted time to reach 1%. Updated using current progress, paired caps and "
                                    "resource-limited scheduling. Longer solver shutdown or verification adds time.",
                    jobs=args.jobs, max_parallel_D6=args.large_jobs, E6_exclusive=True, available_memory_gb=round(available,2),
                    external_workers=len(external),
                    completed=len(complete), failed=len(permanent), blocked=len(blocked), total=len(keys),
                    complete_cells={cell_id(*k):v for k,v in complete.items()},
                    failed_cells={cell_id(*k):failures[k] for k in permanent}, blocked_cells=sorted(cell_id(*k) for k in blocked),
                    active={cell_id(*k):dict(pid=pid, phase=phases.get(k,"starting"), elapsed_s=charges.get(k))
                            for k,pid in active.items()})
        write(root / "status.json", info)
        display = (state, len(complete), len(permanent), tuple(active))
        if display != last_print or time.time() - last_print_time >= args.report_interval:
            names = ", ".join(f"{cell_id(*k)}[{phases.get(k,'starting')}]" for k in active)
            print(f"{state} | completed {len(complete)}/{len(keys)} | failed {len(permanent)} | "
                  f"elapsed {clock_text(elapsed)} | total ~{clock_text(info['estimated_total_wall_s'])} | "
                  f"remaining ~{clock_text(eta)} | {names}", flush=True)
            last_print, last_print_time = display,time.time()
        if state in ("complete","failed"):
            return 0 if state=="complete" else 1
        time.sleep(args.poll)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--seeds", nargs="+", type=int, choices=(1,2,3), default=[1,2,3])
    parser.add_argument("--methods", nargs="+", choices=METHODS, default=list(METHODS),
                        help="The full reference is always included for each selected case and seed.")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--full-cap", type=float, default=3600., help="Outer reference limit in seconds (default 3600), or inf.")
    parser.add_argument("--jobs", type=int, default=min(3,psutil.cpu_count(logical=False) or 1))
    parser.add_argument("--large-jobs", type=int, default=1, help="Maximum concurrent D6 workers. E6 runs alone.")
    parser.add_argument("--min-free-gb", type=float, default=3., help="Free RAM to reserve beyond the estimated B6/D6 worker peaks.")
    parser.add_argument("--max-attempts", type=int, default=2, help="Launch attempts per failed cell per invocation.")
    parser.add_argument("--poll", type=float, default=5.)
    parser.add_argument("--report-interval", type=float, default=15.)
    args = parser.parse_args()
    if (args.full_cap <= 0 or math.isnan(args.full_cap) or min(args.seeds) < 1
            or min(args.jobs,args.large_jobs,args.max_attempts) < 1 or args.min_free_gb < 0
            or min(args.poll,args.report_interval) <= 0):
        parser.error("Provide positive caps, seeds, concurrency and intervals, and a nonnegative free-memory threshold.")
    suffix = "" if args.full_cap == 3600. else "_cap_" + cap_string(args.full_cap)
    root = (args.output or PAPER/"results"/(HERE.name+suffix)).resolve()
    root.mkdir(parents=True, exist_ok=True)
    print("Matched-time ablation:", root, flush=True)
    print("ETA uses historical B6 1% timings and D6/E6 fixed-budget planning proxies until paired references finish.", flush=True)
    try:
        with controller_lock(root/"controller.lock"):
            return monitor(args,root)
    except KeyboardInterrupt:
        print("Interrupted. Repeat the same command to reuse endpoints and adopt or resume workers.", flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())
