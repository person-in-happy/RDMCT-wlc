"""Foreground fixed-budget Table 4 campaign. Relaunch to resume verified work."""
import argparse
import datetime as dt
import importlib
import importlib.metadata
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
import uuid

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
LEX = HERE.parent / "lex_campaign_20261127"
sys.path.insert(0, str(LEX))
from inputs import CASES, case_spec
from runner import controller_lock, duration, process_for, read, save, sha, timestamp

OUT = JMS / "results/table4_comparators_20261127"
METHODS = {"fa_only": "single_objective", "fb_only": "single_objective",
           "nsga2": "nsga_control", "lex_scip": "lex_control", "rl_lex": "lex_control"}
GIB = 1024 ** 3


def endpoint(folder, pointer):
    p = folder / pointer
    meta = read(p)
    if meta["key"] != folder.name or not meta["record"]["valid"]:
        raise ValueError(f"Invalid endpoint identity: {p}")
    if any(sha(p.parent / name) != h for name, h in meta["hashes"].items()):
        raise ValueError(f"Endpoint hash mismatch: {p}")
    return meta


def worker(folder, token):
    attempt = folder / "attempts" / token
    plan = read(attempt / "plan.json")
    spec = read(folder / "spec.json")
    method = spec["method"]
    proc = psutil.Process()
    save(attempt / "identity.json", dict(pid=proc.pid, created=proc.create_time()))
    last = 0.
    phase = None
    try:
        def checkpoint(record, schedule, assignment, force=False):
            nonlocal last, phase
            now = time.monotonic()
            if not force and record.get("stage") == phase and now - last < 5:
                return
            if time.time() > plan["deadline"]:
                return
            if not record.get("valid") or not all(math.isfinite(record["metrics"][k]) for k in ("cmax", "secondary")):
                raise ValueError("Unverified candidate")
            dest = folder / "artifacts" / uuid.uuid4().hex
            save(dest / "schedule.json.gz", schedule)
            names = ["schedule.json.gz"]
            if assignment is not None:
                save(dest / "assignment.json.gz", assignment)
                names.append("assignment.json.gz")
            meta = dict(key=folder.name, record=dict(record, method=method), hashes={n: sha(dest / n) for n in names})
            save(dest / "endpoint.json", meta)
            epoch = time.time()
            if epoch <= plan["deadline"]:
                save(attempt / "latest.json", dict(endpoint=(dest / "endpoint.json").relative_to(folder).as_posix(), epoch=epoch))
                last, phase = now, record.get("stage")

        if sha(HERE / (METHODS[method] + ".py")) != spec["method_sha256"]:
            raise ValueError("Implementation changed after registration")
        impl = importlib.import_module(METHODS[method])
        previous = None
        assignment = None
        if plan["source"]:
            meta = endpoint(folder, plan["source"])
            base = (folder / plan["source"]).parent
            schedule, previous = read(base / "schedule.json.gz"), meta["record"]
            if "assignment.json.gz" in meta["hashes"]:
                assignment = read(base / "assignment.json.gz")
        else:
            schedule = read(JMS / spec["start_schedule"])
        elapsed = plan["prior_seconds"] + time.time() - plan["started"]
        spec.update(elapsed_seconds=elapsed, resume_elapsed_s=elapsed, charged_seconds=elapsed,
                    cell_dir=str(folder), resume_record=previous)
        deadline = time.monotonic() + max(0., plan["deadline"] - time.time() - 1.5)
        result = impl.run(method, schedule, assignment, spec, deadline, checkpoint)
        checkpoint(*result, force=True)
        save(attempt / "exit.json", dict(ok=True, ended=time.time()))
        return 0
    except Exception:
        detail = traceback.format_exc()
        print(detail, flush=True)
        save(attempt / "exit.json", dict(ok=False, ended=time.time(), detail=detail))
        return 1


def initialize(out, keys, methods, seeds, seconds, jobs):
    files = [HERE / f for f in ("campaign.py", "single_objective.py", "lex_control.py", "nsga_control.py")]
    files += [LEX / f for f in ("solver.py", "runner.py", "inputs.py", "campaign_audit.py")]
    files += [HERE.parent / "pareto_rl_dmct_20261119/evolution.py",
              HERE.parent / "terminal_unload_20261125/replay_events.py"]
    specs = {k: case_spec(k) for k in keys}
    manifest = dict(keys=keys, methods=methods, seeds=seeds, budget_seconds=seconds,
                    jobs=jobs, per_job_threads=1, seed_policy=1,
                    scripts={f.relative_to(JMS).as_posix(): sha(f) for f in files},
                    inputs={k: s["input_sha256"] for k, s in specs.items()},
                    programs=next(iter(specs.values()))["program_sources"],
                    versions={lib: importlib.metadata.version(lib) for lib in ("pyscipopt","numpy","torch","scipy","psutil")})
    frozen = out / "manifest.json"
    if frozen.exists() and read(frozen) != manifest:
        raise ValueError("Frozen campaign differs in input, code, software or budget")
    save(frozen, manifest)
    cells = {}
    for k in keys:
        for seed in seeds:
            # Rotate launch order within each matched block, independently of outcomes.
            order = methods[(seed-1) % len(methods):] + methods[:(seed-1) % len(methods)]
            for method in order:
                name = f"{k}__{method}__s{seed}"
                folder = out / "cells" / name
                spec = dict(specs[k], method=method, seed=seed, training_seed=1, budget_seconds=seconds,
                            handoff_seconds=.75*seconds, spbs_seconds=min(60., .25*seconds), memory_mib=5200,
                            method_sha256=sha(HERE / (METHODS[method] + ".py")))
                spath = folder / "spec.json"
                if spath.exists() and read(spath) != spec:
                    raise ValueError(f"Changed cell {name}")
                save(spath, spec)
                state = folder / "state.json"
                if not state.exists():
                    save(state, dict(status="queued", active=None, spent=spec["preparation_seconds"], endpoint=None, retries=0))
                cells[name] = read(state)
                if (folder / "result.json").exists():
                    res = read(folder / "result.json")
                    endpoint(folder, res["endpoint"])
                    if sha(folder / res["endpoint"]) != res["endpoint_sha256"]:
                        raise ValueError(f"Altered result {name}")
                    cells[name].update(status="completed", active=None)
    return cells


def launch(folder, cell, budget):
    token = uuid.uuid4().hex
    now = time.time()
    plan = dict(started=now, deadline=now + max(0., budget-cell["spent"]), token=token,
                prior_seconds=cell["spent"], source=cell["endpoint"])
    attempt = folder / "attempts" / token
    save(attempt / "plan.json", plan)
    cell.update(active=plan, status="running")
    save(folder / "state.json", cell)
    env = os.environ.copy()
    env.update({k: "1" for k in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS","BLIS_NUM_THREADS")})
    with (attempt / "worker.log").open("ab") as log:
        p = subprocess.Popen([sys.executable, "-B", "-u", str(Path(__file__).resolve()),
                              "worker", str(folder), token], cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    process = psutil.Process(p.pid)
    if not (attempt / "identity.json").exists():
        save(attempt / "identity.json", dict(pid=p.pid, created=process.create_time()))
    return process


def stop(proc):
    if proc is None:
        return
    try:
        own = proc.children(recursive=True) + [proc]
        for p in own:
            try:
                p.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(own, timeout=3.)
    except psutil.NoSuchProcess:
        pass


def settle(folder, cell, reason):
    a = cell["active"]
    att = folder / "attempts" / a["token"]
    result = read(att / "exit.json") if (att / "exit.json").is_file() else {}
    used = min(max(0., result.get("ended", time.time()) - a["started"]), a["deadline"] - a["started"])
    cell["spent"] += used
    latest = read(att / "latest.json") if (att / "latest.json").is_file() else {}
    if latest and latest["epoch"] <= a["deadline"]:
        cell["endpoint"] = latest["endpoint"]
    cell["active"] = None
    prev = cell["endpoint"]
    save(att / "accounting.json", dict(reason=reason, charged=used, endpoint=prev))
    if reason in ("pause", "lost") or reason == "worker_error":
        cell["status"] = "queued"
        if reason != "pause":
            cell["retries"] += 1
            if cell["retries"] > 1 or a["deadline"]-a["started"]-used < 3.:
                cell["status"] = "failed"
                cell["error"] = result.get("detail", reason)
    elif not prev:
        cell.update(status="failed", error="No validated cell endpoint before deadline")
    else:
        rec = endpoint(folder, prev)["record"]
        spec = read(folder / "spec.json")
        save(folder / "result.json", dict(case=spec["key"], method=spec["method"], seed=spec["seed"],
             input_sha256=spec["input_sha256"], budget_seconds=spec["budget_seconds"], elapsed_seconds=cell["spent"],
             stop_reason=rec["stop_reason"] if reason == "returned" else reason,
             endpoint=prev, endpoint_sha256=sha(folder / prev), metrics=rec["metrics"]))
        cell["status"] = "completed"
    save(folder / "state.json", cell)


def planning(cells, jobs, budget):
    # At most two simultaneous native 16-wafer workers; the uncapped B-only
    # model is built by at most one worker at a time.
    remaining = []
    for key, c in cells.items():
        if c["status"] not in ("running", "queued"):
            continue
        active = c["active"]
        left = max(0., active["deadline"]-time.time()) if active else max(0., budget-c["spent"])
        remaining.append((key,left))
    heavy = lambda key: key.startswith("n16_") and "__nsga2__" not in key
    return max(sum(t for _,t in remaining)/jobs, sum(t for k,t in remaining if heavy(k))/2,
               sum(t for k,t in remaining if heavy(k) and "__fb_only__" in k),
               max((t for k,t in remaining), default=0.))


def controller(args):
    out, budget, jobs = args.out.resolve(), args.seconds, args.jobs
    with controller_lock(out / "controller.lock") as owner:
        if not owner:
            print("An existing foreground controller owns this queue.")
            return 0
        cells = initialize(out, args.cases, args.methods, args.seeds, budget, jobs)
        old = read(out / "status.json") if (out / "status.json").exists() else {}
        prior = old.get("elapsed_seconds", 0.)
        if old.get("mode") == "running" and any(c["active"] for c in cells.values()):
            now = time.time()
            latest = max(min(c["active"]["deadline"], now) for c in cells.values() if c["active"])
            prior += max(0., latest - old["epoch"])
        start = time.monotonic()
        handles = {}
        last = 0.
        def report(mode):
            now = time.time()
            counts = {s: sum(c["status"] == s for c in cells.values()) for s in ("completed","failed","running","queued")}
            left = planning(cells, jobs, budget)
            elapsed = prior+time.monotonic()-start
            active = {k: dict(spent=c["spent"]+max(0., min(now,c["active"]["deadline"])-c["active"]["started"]),
                              deadline=timestamp(c["active"]["deadline"]))
                      for k,c in cells.items() if c["active"]}
            save(out/"status.json", dict(mode=mode, counts=counts, total=len(cells), active=active, epoch=now,
                 updated=timestamp(now), elapsed_seconds=elapsed, estimated_remaining_seconds=left,
                 estimated_total_seconds=elapsed+left, projected_finish=timestamp(now+left),
                 basis="Remaining declared budgets across worker lanes and exclusive full-size B-only models; memory or queue imbalance may extend the projection."))
            print(f"{timestamp(now)} {mode}, done {counts['completed']}/{len(cells)}, failed {counts['failed']}, "
                  f"active {', '.join(active)}, elapsed {duration(elapsed)}, total~{duration(elapsed+left)}, left~{duration(left)}", flush=True)
        try:
            while any(c["status"] in ("queued","running") for c in cells.values()):
                if (out/"pause.request").exists():
                    (out/"pause.request").unlink()
                    raise KeyboardInterrupt
                changed = False
                for k,c in cells.items():
                    if not c["active"]:
                        continue
                    folder = out/"cells"/k
                    a = c["active"]
                    p = handles.get(k) or process_for(folder,a)
                    exitfile = folder/"attempts"/a["token"]/"exit.json"
                    if exitfile.exists():
                        reason = "returned" if read(exitfile)["ok"] else "worker_error"
                    elif time.time() >= a["deadline"]:
                        stop(p)
                        reason = "wall_limit"
                    elif time.time()-a["started"] > 12 and (not p or not p.is_running()):
                        reason = "lost"
                    else:
                        continue
                    settle(folder,c,reason)
                    handles.pop(k,None)
                    changed=True
                active = [k for k,c in cells.items() if c["active"]]
                if active and psutil.virtual_memory().available < 5 * GIB:
                    # Pause only this campaign's most memory-intensive process.
                    def footprint(key):
                        p = handles.get(key) or process_for(out/"cells"/key, cells[key]["active"])
                        try:
                            return sum(q.memory_info().rss for q in [p, *p.children(recursive=True)]) if p else 0
                        except psutil.Error:
                            return 0
                    largest = max(active, key=footprint)
                    stop(handles.pop(largest, None) or process_for(out/"cells"/largest, cells[largest]["active"]))
                    cells[largest]["memory_pause"] = True
                    settle(out/"cells"/largest, cells[largest], "pause")
                    active.remove(largest)
                    changed = True
                for k,c in cells.items():
                    if len(active)>=jobs:
                        break
                    if c["status"]!="queued":
                        continue
                    gib=psutil.virtual_memory().available/GIB
                    big=k.startswith("n16_") and "__nsga2__" not in k
                    full=big and "__fb_only__" in k
                    others=[n for n in active if n.startswith("n16_") and "__nsga2__" not in n]
                    if (c.get("memory_pause") and (active or gib<11)
                            or any(cells[n].get("memory_pause") for n in active)):
                        continue
                    if (gib < (9 if full else 7) or (big and len(others)>=2)
                            or (full and any("__fb_only__" in n for n in others))):
                        continue
                    handles[k]=launch(out/"cells"/k,c,budget)
                    active.append(k)
                    changed=True
                if changed or time.monotonic()-last>=12:
                    report("running")
                    last=time.monotonic()
                time.sleep(.45)
        except KeyboardInterrupt:
            for k,c in cells.items():
                if c["active"]:
                    stop(handles.get(k) or process_for(out/"cells"/k,c["active"]))
                    settle(out/"cells"/k,c,"pause")
            report("paused")
            return 130
        failed = any(c["status"]=="failed" for c in cells.values())
        report("failed" if failed else "completed")
        return int(failed)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    subs=parser.add_subparsers(dest="action",required=True)
    run=subs.add_parser("run")
    run.add_argument("--out",type=Path,default=OUT)
    run.add_argument("--seconds",type=float,default=240.)
    run.add_argument("--jobs",type=int,default=4)
    run.add_argument("--cases",nargs="+",choices=CASES,default=list(CASES))
    run.add_argument("--methods",nargs="+",choices=METHODS,default=list(METHODS))
    run.add_argument("--seeds",nargs="+",type=int,default=[1,2,3])
    child=subs.add_parser("worker")
    child.add_argument("folder",type=Path)
    child.add_argument("token")
    args=parser.parse_args()
    if args.action=="worker":
        sys.exit(worker(args.folder,args.token))
    if args.seconds<=0 or args.jobs<1 or len(set(args.seeds))!=len(args.seeds):
        parser.error("Invalid budget, worker count or seeds")
    sys.exit(controller(args))
