"""Reconcile the two fixed-budget campaigns and resume verified timing-handoff failures."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

import psutil

import campaign


HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
B3 = JMS / "results" / "fixed_cut_b3_20261201"
BDE = campaign.OUTPUT
MONITOR = B3 / "fixed_clock_recovery"
ERROR = b"Active-event model rejected verified handoff clocks"
SMALL = ("full", "hem", "scip")
SPECS = ((B3, ("B3",), SMALL), (BDE, campaign.CASES, campaign.ARMS))


def ledger(base, cases, arms):
    return {f"{case}__s{seed}__{arm}": (case, seed, arm)
            for case in cases for seed in campaign.SEEDS for arm in arms}


def existing_recovery():
    for process in psutil.process_iter(["cmdline"], ad_value=None):
        argv = process.info["cmdline"] or []
        matches = [v for v in argv if v.lower().endswith(("\\recover_timing.py", "\\resume_fixed_handoffs.py"))]
        if any(Path(v).parent == HERE for v in matches):
            return True
    return False


def reconcile(base, cases, arms, keys, state):
    if len(keys) != len(cases) * len(arms) * len(campaign.SEEDS):
        return False
    if sorted(state.get("verified_keys", [])) == sorted(keys) and state.get("failed") == 0:
        return True
    try:
        with campaign.locked(base / "controller.lock"):
            for key, identity in ledger(base, cases, arms).items():
                if not campaign.check_endpoint(base, key, identity):
                    raise ValueError(f"Endpoint changed during reconciliation: {key}")
            if any(campaign.running(row["pid"],row["birth_s"])
                   for row in campaign.read(base / "workers.json", {}).values()):
                return False
            evidence = base / "fixed_clock_recovery" / "status_before_reconciliation.json"
            if not evidence.exists():
                campaign.save(evidence, state)
            def reject_launch(*args, **kwargs):
                raise RuntimeError("The completion recount has no authority to launch solvers")
            with patch.multiple(campaign, CASES=cases, ARMS=arms, launch=reject_launch,
                                SLOTS=state["max_workers"], PEAK_GIB=state["estimated_peak_GiB"],
                                RESERVE_GIB=3.5 if base == B3 else 4.5):
                campaign.supervise(base)
        return True
    except BlockingIOError:
        return False


def original_failures(base, key):
    return [p.name for p in (base / "cells" / key).glob("worker_attempt*.log")
            if ERROR in p.read_bytes()]


def recovery_request(base, identity, directory):
    case, seed, arm = identity
    stamp = time.strftime("%Y%m%d_%H%M%S")
    log_path = directory / f"timing_recovery_monitor_{stamp}.log"
    cmd = [sys.executable, "-B", "-u", "-X", "utf8", str(HERE / "recover_timing.py"),
           "--base", str(base), "--case", case, "--seed", str(seed), "--arm",arm]
    env = dict(os.environ, PYTHONHASHSEED="0", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
               OPENBLAS_NUM_THREADS="1", CUDA_VISIBLE_DEVICES="")
    with log_path.open("a",encoding="utf8") as log:
        proc = subprocess.Popen(cmd, cwd=JMS, stdout=log, stderr=subprocess.STDOUT, env=env)
    return proc, log_path


def main(once=False):
    MONITOR.mkdir(parents=True, exist_ok=True)
    saved = MONITOR / "reconciliation.json"
    previous = campaign.read(saved,{})
    failures = previous.get("failed_repairs", {})
    active = None
    start = time.time()
    while True:
        if active and active[1].poll() is not None:
            key, proc, log = active
            if proc.returncode:
                failures[key] = {"exit_code":proc.returncode,"log":str(log),"epoch_s":time.time()}
            active = None
        found = {}
        next_jobs = []
        for base, cases, arms in SPECS:
            tasks = ledger(base,cases,arms)
            status = campaign.read(base / "status.json",{})
            verified = [key for key, identity in tasks.items() if campaign.check_endpoint(base,key,identity)]
            rem = status.get("remaining_s")
            reconciled = False if once else reconcile(base,cases,arms,verified,status)
            found[base.name] = dict(verified=len(verified),total=len(tasks),explicit_original_failures=list(status.get("failures",{})),
                                    verified_keys=verified,reconciled=reconciled,official_remaining_estimate_s=rem)
            for key in status.get("failures",{}):
                if key in verified or key in failures or key in status.get("active",{}):
                    continue
                case = tasks[key][0]
                directory = base / "cells" / key
                if (case in ("B3","B6","D6") and (directory/"primary.json").is_file()
                        and (directory/"handoff.json").is_file() and len(original_failures(base,key)) >= 2):
                    next_jobs.append((key,base,tasks[key],directory))
        busy = bool(active) or existing_recovery()
        free = psutil.virtual_memory().available / campaign.GIB
        if not once and not busy:
            for key, base, identity, directory in next_jobs:
                required = 8.2 if identity[0] == "D6" else 6.0
                if free < required:
                    continue
                # A controller may have independently relaunched a cell after the status read.
                try:
                    with campaign.locked(directory/"worker.lock"):
                        pass
                except BlockingIOError:
                    continue
                proc, log = recovery_request(base,identity,directory)
                active = (key,proc,log)
                busy = True
                break
        elapsed = time.time() - start + previous.get("elapsed_s",0.)
        rem = max((v["official_remaining_estimate_s"] or 0.) for v in found.values())
        data = dict(campaigns=found,failed_repairs=failures,active_recovery=active[0] if active else None,
                    recovery_or_serial_queue_live=busy,qualified_queue=[v[0] for v in next_jobs],
                    available_GiB=free,elapsed_s=elapsed,estimated_remaining_s=rem,estimated_total_s=elapsed+rem,
                    time_basis="Parallel campaigns' current official outstanding wall-time estimates; RAM and recovery may change them.",
                    updated_epoch_s=time.time())
        print(" | ".join(f"{name}: {v['verified']}/{v['total']} verified" for name,v in found.items())+
              f" | registered timing failures pending {len(next_jobs)}, recovery running {busy}, failed repairs {len(failures)}, "
              f"elapsed {elapsed/3600:.2f} h, expected total ~{(elapsed+rem)/3600:.2f} h, "
              f"remaining ~{rem/3600:.2f} h, RAM free {free:.1f} GiB",flush=True)
        if once:
            return
        campaign.save(saved, data)
        if all(v["reconciled"] for v in found.values()) and not active:
            return
        time.sleep(15.)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only-once",action="store_true")
    args = parser.parse_args()
    if args.read_only_once:
        main(once=True)
    else:
        MONITOR.mkdir(parents=True, exist_ok=True)
        with campaign.locked(MONITOR / "reconciliation.lock"):
            main()
