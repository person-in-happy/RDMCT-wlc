"""Resumable Table 2 extension, with one primary trace per physical instance."""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import asdict
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import math
import msvcrt
import os
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results" / HERE.name
RECIPES = ("4x1", "2x2", "mixed")
GAPS = (.10, .01, .0001)
SLOTS = 3
WIDTHS = (4, 12, 32)
# (time-window width, reorder band, seconds per CP solve, direction).
SWEEPS = ((560, 100, 2.5, False), (760, 140, 4., True))
B_SECONDS = 90.
for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[name] = "1"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def packed(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def save(path, obj):
    put(path, packed(obj))


def read(path):
    return json.loads(path.read_bytes())


def csv_out(path, rows):
    f = io.StringIO(newline="")
    w = csv.DictWriter(f, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(rows)
    put(path, f.getvalue().encode("utf-8-sig"))


def gap(ub, lb):
    if lb > ub + 2e-5 or lb < -2e-5 or not math.isfinite(ub + lb):
        raise ValueError(f"Inconsistent objective certificate {lb}, {ub}")
    if abs(ub) < 1e-8 and abs(lb) < 1e-8:
        return 0.
    return max(0., (ub - lb) / min(abs(ub), abs(lb))) if min(ub, lb) > 0 else None


def met(value, threshold):
    return value is not None and value <= threshold + 1e-8


def archive(folder, schedule):
    data = packed(schedule)
    key = sha(data)
    file = folder / "schedules" / (key + ".json.gz")
    if not file.exists():
        put(file, gzip.compress(data, compresslevel=4, mtime=0))
    return key


def restore(folder, key):
    data = gzip.decompress((folder / "schedules" / (key + ".json.gz")).read_bytes())
    if sha(data) != key:
        raise ValueError(f"Schedule hash mismatch {key}")
    return json.loads(data)


def cases(smoke):
    return [(4, "mixed")] if smoke else [(n, r) for n in (50, 75, 100) for r in RECIPES]


def contract(smoke):
    import importlib.metadata as md
    used = [HERE/f for f in ("campaign.py","large_endpoints.py","large_bounds.py","audit_large.py")]
    dependencies = {
        "experiments/scale75_20261118": ["packing", "patterns", "timing"],
        "experiments/scale75_repack_20261118": ["search", "neighborhood"],
        "experiments/pareto_rl_dmct_20261119": ["common", "decoder"],
        "experiments/pareto75_thesis_20261119": ["large75"],
        "tools": ["incumbent_sublevel"],
        "experiments/square_residence_20261125": ["score"],
        "model4_pjob_nonprocessing_20261103": ["model", "pjobs", "pjob_order", "run_experiments",
                                               "validate", "physical_validate", "seed", "grippers"],
    }
    for base, names in dependencies.items():
        used.extend(JMS / base / (name + ".py") for name in names)
    return dict(cases=cases(smoke), thresholds=GAPS, seed=1, H=10, D=8, horizon=100000,
                first_stage="Replay-verified primal portfolio and a bound on the unrestricted front-first instance",
                handoff="First checked relative global gap; if absent use the common end-of-portfolio incumbent, labelled separately",
                secondary="Fixed handoff structure, product return cap, squared within-recipe residence range",
                widths=WIDTHS, sweeps=SWEEPS, secondary_seconds=B_SECONDS, slots=SLOTS, threads=1,
                recovery="Atomic primary-step and secondary-target receipts; interrupted native solves restart from the saved incumbent with charged seconds deducted",
                python=sys.version, packages={p: md.version(p) for p in ("numpy","scipy","ortools","pyscipopt")},
                sources={p.relative_to(JMS).as_posix(): sha(p.read_bytes()) for p in sorted(used)})


def budget_call(folder, name, allowance, run):
    """Timer stops between runs. Bound an unobserved interruption by one pulse."""
    timer = folder / "timers" / (name + ".json")
    prev = read(timer) if timer.exists() else {}
    spent = min(allowance, prev.get("charged_s", 0.) + (1. if prev.get("running") else 0.))
    remaining = allowance - spent
    if remaining < .02:
        return None
    start = time.monotonic()
    stop = threading.Event()
    def record(running):
        save(timer, dict(charged_s=min(allowance, spent+time.monotonic()-start), running=running))
    def pulse():
        while not stop.wait(1):
            record(True)
    record(True)
    th = threading.Thread(target=pulse, daemon=True)
    th.start()
    try:
        return run(remaining)
    finally:
        stop.set()
        th.join()
        record(False)


def check_receipt(folder):
    endpoint = folder / "done.json"
    if not endpoint.exists():
        return False
    record = read(endpoint)
    if sha((folder / "grid.json").read_bytes()) != record["grid_sha256"]:
        raise ValueError(f"Grid checksum mismatch in {folder}")
    return True


def worker(base, n, recipe, smoke, pause_after_primary=False):
    from large_bounds import bounds
    from large_endpoints import make_config, make_packing, build_primary, fixed_secondary
    from audit_large import audit_schedule, audit_structure
    from score import metrics
    inputs = read(base / "protocol.json")
    cfg = make_config(n, recipe)
    spec = asdict(cfg)
    folder = base / f"n{n}_{recipe}"
    folder.mkdir(exist_ok=True)
    lock = (folder / "worker.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return
    token = sha(packed([inputs, spec]))
    if check_receipt(folder):
        if read(folder/"done.json")["input"] != token:
            raise ValueError("Stale completed case")
        return
    cache = folder / "case.json"
    state = read(cache) if cache.exists() else dict(input=token, trace=[], completed_steps=[], secondary={})
    if state["input"] != token:
        raise ValueError("Checkpoint does not match case and frozen code")
    save(folder / "config.json", spec)
    nf = sum(p["4x1"] for p in cfg.load_ports.values())
    cert = bounds(nf, n-nf, 10)
    save(folder / "global_bound.json", cert)
    lower = float(cert["lower"])
    def commit():
        save(cache, state)
    def announce(stage):
        save(folder/"activity.json", dict(stage=stage, steps=len(state["completed_steps"]),
                                         secondary=len(state["secondary"]), updated=time.time()))
    def observe(schedule, meta, step):
        score = metrics(schedule)
        ub = score["cmax"]
        if not state["trace"] or ub < state["trace"][-1]["f_A"]-1e-6:
            audit_schedule(schedule, spec)
            key = archive(folder, schedule)
            state["trace"].append(dict(step=step, schedule=key, f_A=ub, f_B=score["secondary"],
                                       lower=lower, achieved_gap=gap(ub, lower)))
            state["plan"] = meta["plan"]
            state["starts"] = meta["starts"]
    def reached_all():
        return state["trace"] and met(state["trace"][-1]["achieved_gap"], GAPS[-1])
    # Replaying completed beam levels costs nothing on a resumed run.
    for width in ((4,) if smoke else WIDTHS):
        name = f"beam_{width}"
        if name in state["completed_steps"] or reached_all():
            continue
        announce(name)
        schedule, meta = build_primary(cfg, width=width)
        observe(schedule, meta, name)
        state["completed_steps"].append(name)
        commit()
        if pause_after_primary:
            print("Recovery test: stopping after the first archived primary witness.",flush=True)
            raise SystemExit(75)
    if not smoke and not reached_all():
        sys.path[:0] = [str(JMS/"experiments/scale75_repack_20261118"),str(JMS/"tools")]
        from search import flexible_blocks, fixed_timing
        from neighborhood import WindowSearch, window_sequence
        blocks = flexible_blocks(make_packing(cfg), state["plan"])
        problem = WindowSearch(cfg, blocks)
        for sweep, (width, band, seconds, backward) in enumerate(SWEEPS):
            tag = f"sweep{sweep}"
            if tag not in state:
                state[tag] = window_sequence(problem.finish(state["starts"]), width, backward)
                commit()
            for index, (lo, hi) in enumerate(state[tag]):
                name = f"{tag}_{index}"
                if name in state["completed_steps"] or reached_all():
                    continue
                announce(name)
                outcome = budget_call(folder, name, seconds, lambda t: problem.solve(state["starts"], lo, hi, band, t))
                if outcome is not None:
                    proposal, log = outcome
                    if log["upper_after"] < state["trace"][-1]["f_A"]-1e-6:
                        try:
                            candidate = fixed_timing(cfg, blocks, proposal).schedule(proposal)
                            observe(candidate, dict(plan=state["plan"], starts=proposal), name)
                        except ValueError as exc:
                            log["candidate_rejected_by_replay"] = str(exc)
                    state.setdefault("window_records", {})[name] = log
                state["completed_steps"].append(name)
                commit()
    grid = []
    for ga in GAPS:
        hit = next((r for r in state["trace"] if met(r["achieved_gap"], ga)), None)
        hand = hit or state["trace"][-1]
        key = hand["schedule"]
        parent = restore(folder, key)
        for gb in GAPS:
            cell = f"{key}_{gb}"
            if cell not in state["secondary"]:
                announce("fixed_process_" + str(gb))
                answer = budget_call(folder, cell, B_SECONDS, lambda t: fixed_secondary(parent, gb, seconds=t))
                if answer is None:
                    # The interruption consumed the native budget; the handoff remains feasible.
                    answer = parent, dict(lower=0., method="nonnegative objective",stop_reason="interrupted_budget_exhausted")
                sched, meta = answer
                audit_schedule(sched, spec)
                audit_structure(parent, sched)
                obj = metrics(sched)
                if obj["cmax"] > hand["f_A"]+2e-5 or obj["secondary"] > hand["f_B"]+2e-5:
                    raise ValueError("Invalid secondary witness or worse than its warm start")
                lb = float(meta["lower"])
                state["secondary"][cell] = dict(schedule=archive(folder,sched), f_A=obj["cmax"],
                    f_B=obj["secondary"], lower=lb, achieved_gap=gap(obj["secondary"],lb),
                    method=meta["method"], stop=meta["stop_reason"], detail=meta)
                commit()
            sec = state["secondary"][cell]
            grid.append(dict(n=n,recipe=recipe,g_A=ga,g_B=gb,seed=1,
                primary_status="gap_met" if hit else "portfolio_limit",primary_step=hand["step"],
                handoff_f_A=hand["f_A"],primary_lower=lower,actual_A_gap=hand["achieved_gap"],
                secondary_status="gap_met" if met(sec["achieved_gap"],gb) else "gap_not_certified",
                secondary_reason=sec["stop"],f_A=sec["f_A"],f_B=sec["f_B"],
                secondary_lower=sec["lower"],actual_B_gap=sec["achieved_gap"],
                handoff_sha256=key,schedule_sha256=sec["schedule"]))
    save(folder/"grid.json",grid)
    save(folder/"done.json",dict(input=token,grid_sha256=sha((folder/"grid.json").read_bytes()),cells=len(grid)))
    announce("complete")


def live(record):
    try:
        p = psutil.Process(record["pid"])
        return p.is_running() and abs(p.create_time()-record["created"]) < .1
    except (psutil.NoSuchProcess, KeyError):
        return False


def validate(base):
    from large_endpoints import make_config
    from audit_large import audit_schedule, audit_structure
    from score import metrics
    all_rows, audits = [], []
    protocol=read(base/"protocol.json")
    for n,recipe in protocol["cases"]:
        folder = base/f"n{n}_{recipe}"
        assert check_receipt(folder)
        state=read(folder/"case.json")
        spec=asdict(make_config(n,recipe))
        assert state["input"]==sha(packed([protocol,spec]))
        rows=read(folder/"grid.json")
        assert {(r["g_A"],r["g_B"]) for r in rows} == {(a,b) for a in GAPS for b in GAPS} and len(rows)==9
        schedules = {key:restore(folder,key) for r in rows for key in (r["handoff_sha256"],r["schedule_sha256"])}
        results = {key:audit_schedule(s, spec) for key,s in schedules.items()}
        pairs = set()
        for row in rows:
            pa=schedules[row["handoff_sha256"]]; child=schedules[row["schedule_sha256"]]
            pair=row["handoff_sha256"],row["schedule_sha256"]
            if pair not in pairs:
                audit_structure(pa,child)
                pairs.add(pair)
            a,b=metrics(pa),metrics(child)
            assert abs(a["cmax"]-row["handoff_f_A"])<=2e-5 and abs(b["cmax"]-row["f_A"])<=2e-5
            assert abs(b["secondary"]-row["f_B"])<=2e-5 and b["cmax"]<=a["cmax"]+2e-5
            assert (row["primary_status"]=="gap_met")==met(gap(a["cmax"],row["primary_lower"]),row["g_A"])
            assert (row["secondary_status"]=="gap_met")==met(gap(b["secondary"],row["secondary_lower"]),row["g_B"])
        audits.append(dict(case=folder.name, distinct_schedules=len(schedules), parent_child_pairs=len(pairs), checks=results))
        all_rows.extend(rows)
    csv_out(base/"threshold_cells.csv",all_rows)
    save(base/"validation.json",dict(cases=len(audits), cells=len(all_rows),
        dual_threshold_met=sum(r["primary_status"]==r["secondary_status"]=="gap_met" for r in all_rows),
        primary_gap_met_cells=sum(r["primary_status"]=="gap_met" for r in all_rows),
        secondary_gap_met_cells=sum(r["secondary_status"]=="gap_met" for r in all_rows),
        csv_sha256=sha((base/"threshold_cells.csv").read_bytes()), case_audits=audits))


def supervise(base, smoke, stop_after=None):
    base.mkdir(parents=True,exist_ok=True)
    lock=(base/"controller.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        print("An active foreground controller already owns this campaign.",flush=True)
        return
    protocol = contract(smoke)
    file = base / "protocol.json"
    if file.exists() and packed(read(file)) != packed(protocol):
        raise ValueError("Frozen contract differs from current code; preserve this run")
    save(file,protocol)
    start=time.monotonic()
    old=read(base/"status.json") if (base/"status.json").exists() else {}
    carried=old.get("elapsed_s",0.)
    children={}
    tasks=cases(smoke)
    sizes={f"n{n}_{r}":n for n,r in tasks}
    output=base/"status.json"
    while True:
        done, active, waiting, errors, durations = [], {}, [], {}, defaultdict(list)
        for n,recipe in tasks:
            key=f"n{n}_{recipe}"; folder=base/key
            if check_receipt(folder):
                done.append(key)
                if (folder/"launch.json").exists():
                    durations[n].append(max(1,(folder/"done.json").stat().st_mtime-read(folder/"launch.json")["started"]))
                continue
            record=read(folder/"launch.json") if (folder/"launch.json").exists() else {}
            if live(record):
                info=read(folder/"activity.json") if (folder/"activity.json").exists() else {}
                active[key]=info.get("stage","starting")
            elif key in children and children[key].poll() not in (None,0):
                errors[key]=children[key].returncode
            else:
                waiting.append((n, recipe))
        for n,recipe in waiting:
            if errors or len(active)>=SLOTS or psutil.virtual_memory().available<3.5*1024**3:
                break
            key=f"n{n}_{recipe}"; folder=base/key; folder.mkdir(exist_ok=True)
            cmd=[sys.executable,"-B","-u","-X","utf8",str(Path(__file__).resolve()),"--worker",str(n),recipe]
            if smoke:cmd.append("--smoke")
            with (folder/"console.log").open("ab") as log:
                p=subprocess.Popen(cmd,stdout=log,stderr=log)
            children[key]=p
            save(folder/"launch.json",dict(pid=p.pid,created=psutil.Process(p.pid).create_time(),started=time.time()))
            active[key]="starting"
        elapsed=carried+time.monotonic()-start
        def estimate(n):
            ratios=[v/m for m,times in durations.items() for v in times]
            return statistics.median(durations[n]) if durations[n] else (n*statistics.median(ratios) if ratios else 2.8*n+65)
        queue=[0.]*SLOTS
        for key in list(active)+[k for k in sizes if k not in active and k not in done]:
            n=sizes[key];left=estimate(n)
            if key in active:
                left=max(15,left-(time.time()-read(base/key/"launch.json")["started"]))
            i=queue.index(min(queue));queue[i]+=left
        eta=max(queue) if len(done)!=len(tasks) else 0
        progress=dict(completed=len(done),expected=len(tasks),grid_cells_written=len(done)*9,
            expected_cells=len(tasks)*9,failed=errors,active=active,elapsed_s=elapsed,
            estimated_total_s=elapsed+eta,remaining_s=eta,concurrency=SLOTS,threads_per_solver=1,
            estimate_basis="Current same-size median, else measured seconds/wafer. Before first result: historical local-window budgets plus fixed-structure solves. Terminal replay extra.")
        save(output,progress)
        print(f"{len(done)}/{len(tasks)} instances | cells {len(done)*9}/{len(tasks)*9} | failures {len(errors)} | "
              f"active {active} | elapsed {elapsed/60:.1f} min | total ~{(elapsed+eta)/60:.1f} min | remaining ~{eta/60:.1f} min",flush=True)
        if errors:raise RuntimeError(f"See per-case console.log: {errors}")
        if len(done)==len(tasks):break
        if stop_after and time.monotonic()-start>=stop_after:
            return
        time.sleep(6 if not smoke else 1)
    print("Independent schedule and threshold audit in progress.",flush=True)
    began=time.monotonic()
    validate(base)
    progress.update(verified=True,validation_s=time.monotonic()-began,remaining_s=0,
                    elapsed_s=carried+time.monotonic()-start)
    progress["estimated_total_s"]=progress["elapsed_s"]
    save(output,progress)
    print(f"Verified {len(tasks)*9} grid records; total {progress['elapsed_s']/60:.1f} min.",flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker",nargs=2,metavar=("N","RECIPE"))
    parser.add_argument("--smoke",action="store_true")
    parser.add_argument("--pause-smoke-after-primary",action="store_true")
    parser.add_argument("--prepare-smoke",action="store_true")
    parser.add_argument("--audit",action="store_true")
    parser.add_argument("--detach-after",type=float,help="handover a live supervisor, for the recovery check")
    args=parser.parse_args()
    target=OUT/"recovery_smoke" if args.smoke else OUT
    if args.prepare_smoke:
        if not args.smoke: parser.error("The recovery fixture is isolated from research data.")
        target.mkdir(parents=True,exist_ok=True)
        file=target/"protocol.json"
        proto=contract(True)
        if file.exists() and packed(read(file))!=packed(proto): raise ValueError("Existing recovery test differs")
        save(file,proto)
    elif args.worker:
        if args.pause_smoke_after_primary and not args.smoke: parser.error("Test interruptions are smoke-only.")
        worker(target,int(args.worker[0]),args.worker[1],args.smoke,args.pause_smoke_after_primary)
    elif args.audit:
        validate(target)
    else:
        supervise(target,args.smoke,args.detach_after)
