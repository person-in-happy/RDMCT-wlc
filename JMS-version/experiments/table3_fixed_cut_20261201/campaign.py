"""Reproduce the Table 2 B3/B6 root-cut comparison at identical SCIP row order."""
import gzip
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import time
from statistics import median

import psutil

SCRIPT = Path(__file__).resolve()
JMS = SCRIPT.parents[2]
BACKEND = JMS / "model4_pjob_nonprocessing_20261103"
ARCHIVE = JMS / "results/review_d_cuts_20261105_r1"
OUTPUT = JMS / "results/table3_fixed_cut_20261201"
SEEDS = {"B3": (0, 10, 18), "B6": (97, 14, 18)}
METHODS = ("scip", "hem", "proposed")
NAMES = {"scip": "SCIP default", "hem": "HEM", "proposed": "RL-DMCT-S"}
T = 300


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    os.replace(temp, path)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def stem(case):
    return "n4_H3_mixed_dual" if case == "B3" else "n4_H10_mixed_dual"


def key(case, seed, method):
    return f"{case}__s{seed}__{method}"


def archived(case, seed, method):
    return ARCHIVE / "runs" / f"{stem(case)}__s{seed}__{method}"


def lp_digest(run):
    return sha(gzip.decompress((run / "model.lp.gz").read_bytes()))


def reference(case, seed):
    return archived(case, seed, "proposed")


def candidates(case, seed, method):
    return sorted((OUTPUT / "attempts" / key(case, seed, method)).glob("*"), reverse=True)


def usable(case, seed, method):
    anchor = reference(case, seed)
    expected = lp_digest(anchor)
    for run in [archived(case, seed, method), *candidates(case, seed, method)]:
        if not (run / "result.json").is_file():
            continue
        if lp_digest(run) != expected:
            continue
        m, p, r = [read(run / f) for f in ("manifest.json", "phase1.json", "result.json")]
        a = read(anchor / "manifest.json")
        same = ("assets", "config", "seed", "time_limit", "stage2_limit", "initialization",
                "initialization_budget", "warm_start_sha256", "cleaning_rule", "cut_profile")
        check(all(m.get(k) == a.get(k) for k in same), f"Protocol mismatch in {run}")
        check(m["method"] == method and m["policy"] == read(ARCHIVE / "campaign.json")["policies"][method],
              f"Unexpected selector in {run}")
        check(p["status"] == "timelimit" and p["solve_seconds"] >= T - .05 and
              p["primal_dual_integral"] == r["primary_primal_dual_integral"], f"Incomplete solution in {run}")
        if p["solutions"]:
            check(p["original_model_check"] and r["result_eligible"] and p["validation"]["valid"], str(run))
        if m.get("warm_start"):
            check(read(run / "warm_start_check.json")["accepted"], f"Warm start rejected in {run}")
        return run
    return None


def worker(case, seed, method, out):
    sys.path.insert(0, str(BACKEND))
    from run_experiments import solve
    warm = ARCHIVE / "warm" / f"{stem(case)}.json" if case == "B6" else None
    solve(ARCHIVE / "configs" / f"{stem(case)}.json", out, T, 0., seed, warm_start=warm,
          method=method, memory_mb=11520, training_seed=1, initialization="none", initialization_budget=0)


def live(meta):
    if not meta:
        return False
    try:
        process = psutil.Process(meta["pid"])
        return abs(process.create_time() - meta["created"]) < .01 and process.is_running()
    except psutil.NoSuchProcess:
        return False


def supervise():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    lock = (OUTPUT / "supervisor.lock").open("a+b")
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print("A supervisor already owns this campaign. See status.json.")
        return
    print("Table 3 | B3/B6 | matched LP | 300 s/seed | 1 GPU and 1 CPU lane", flush=True)
    tasks = [(c, s, m) for c in SEEDS for s in (1, 2, 3) for m in METHODS]
    campaign = read(ARCHIVE / "campaign.json")
    for name, expected in campaign["assets"].items():
        check(sha((JMS.parent / name).read_bytes()) == expected, f"Archived code mismatch: {name}")
    for policy in campaign["policies"].values():
        if policy:
            check(sha(Path(policy["checkpoint"]).read_bytes()) == policy["sha256"], policy["checkpoint"])
    state_path = OUTPUT / "processes.json"
    tracked = read(state_path) if state_path.is_file() else {}
    status_path = OUTPUT / "status.json"
    started = time.time()
    prior = read(status_path) if status_path.exists() else {}
    prior_elapsed = prior.get("elapsed_s", 0)
    if prior and any(live(data) for data in prior.get("active", {}).values()):
        prior_elapsed += max(0, started - status_path.stat().st_mtime)
    already_done = {}
    failed_this_session = set()
    while True:
        for c, s, m in tasks:
            task = key(c, s, m)
            if task in already_done:
                continue
            finished = usable(c, s, m)
            if finished:
                already_done[task] = finished
            elif task in tracked and not live(tracked[task]):
                if tracked[task].get("session_start") == started:
                    failed_this_session.add(task)
                tracked.pop(task)
        active = {name: data for name, data in tracked.items() if live(data)}
        for lane in ("gpu", "cpu"):
            if any(a["lane"] == lane for a in active.values()) or psutil.virtual_memory().available < 4.5*2**30:
                continue
            for c, s, m in tasks:
                task = key(c, s, m)
                if task in already_done or task in active or task in failed_this_session or ("cpu" if m == "scip" else "gpu") != lane:
                    continue
                parent = OUTPUT / "attempts" / task
                parent.mkdir(parents=True, exist_ok=True)
                number = max((int(v.name) for v in parent.iterdir() if v.is_dir()), default=0) + 1
                out = parent / f"{number:03d}"
                cmd = [sys.executable, "-u", str(SCRIPT), "worker", c, str(s), m, str(out)]
                with (parent / f"{number:03d}.log").open("wb") as log:
                    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                            env=os.environ | {"PYTHONHASHSEED": str(SEEDS[c][s-1])},
                                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
                data = dict(pid=proc.pid, created=psutil.Process(proc.pid).create_time(),
                            lane=lane, attempt=str(out), session_start=started, launched=time.time())
                active[task] = tracked[task] = data
                save(state_path, tracked)
                break
        now = time.time()
        elapsed = prior_elapsed + now-started
        pending = [key(*t) for t in tasks if key(*t) not in already_done and key(*t) not in failed_this_session]
        remaining = []
        estimates = {}
        for lane in ("gpu", "cpu"):
            observed = [(d / "result.json").stat().st_mtime - tracked[k]["launched"]
                        for k, d in already_done.items() if k in tracked and tracked[k]["lane"] == lane
                        and d == Path(tracked[k]["attempt"]) and (d / "result.json").is_file()]
            estimate = median(observed) if observed else 315
            estimates[lane] = dict(seconds_per_run=estimate, comparable_completed=len(observed))
            costs = []
            for name in pending:
                if (name.endswith("__scip") and lane == "cpu") or (not name.endswith("__scip") and lane == "gpu"):
                    spent = now-active[name]["launched"] if name in active else 0
                    costs.append(max(0, estimate-spent))
            remaining.append(sum(costs))
        eta = max(remaining)
        status = dict(completed=len(already_done), total=len(tasks), reused=sum(ARCHIVE in d.parents for d in already_done.values()),
                      failed=sorted(failed_this_session), active=active, elapsed_s=elapsed, remaining_s=eta,
                      total_estimate_s=elapsed+eta, lane_estimates=estimates,
                      estimate_basis="Per-lane median completed wall time, initially 300 s SCIP plus 15 s run overhead; one GPU and one CPU lane.",
                      recovery="Adopt live workers by PID and creation time. Reuse only full 300 s trajectories with verified LP and inputs. Interrupted SCIP trees cannot be serialized with their continuous native PDI. Preserve the attempt and its logs; rerun that cell from its assigned start. Incomplete attempts are excluded from inference.")
        save(status_path, status)
        print(f"{len(already_done)}/{len(tasks)} complete, {len(failed_this_session)} failed | {', '.join(active)} | "
              f"elapsed {elapsed/60:.1f} min, total {(elapsed+eta)/60:.1f} min, remaining {eta/60:.1f} min", flush=True)
        if not pending and not active:
            if failed_this_session:
                raise RuntimeError(f"Failed workers: {sorted(failed_this_session)}")
            break
        time.sleep(10)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        supervise()
    else:
        _, action, case, seed, method, output = sys.argv
        check(action == "worker" and case in SEEDS and method in METHODS, "Unknown worker")
        worker(case, int(seed), method, Path(output))
