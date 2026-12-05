"""Run the H=3 large-instance extension of the frozen front-first Table 2 experiment."""
import argparse
from collections import defaultdict
from dataclasses import asdict, replace
import msvcrt
from pathlib import Path
import statistics
import subprocess
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results" / HERE.name
BASE = HERE.parent / "table2_large_20261201"
sys.path.insert(0, str(BASE))
import campaign as original
from campaign import (GAPS, WIDTHS, SWEEPS, B_SECONDS, SLOTS, archive, budget_call, cases,
                      check_receipt, csv_out, gap, live, met, packed, read, restore, save, sha)


def make_config(n, recipe):
    from large_endpoints import make_config as original_config
    return replace(original_config(n, recipe), cleaning_interval=3)


def contract(smoke):
    settings = original.contract(smoke)
    settings["H"] = 3
    settings["sources"][Path(__file__).relative_to(JMS).as_posix()] = sha(Path(__file__).read_bytes())
    return settings


def historical_seconds(tasks):
    history = defaultdict(list)
    for n, recipe in tasks:
        folder = JMS / "results" / BASE.name / f"n{n}_{recipe}"
        if (folder / "done.json").is_file():
            history[n].append(max(1., (folder/"done.json").stat().st_mtime - read(folder/"launch.json")["started"]))
    return {n: statistics.median(history[n]) if history[n] else 15. for n, _ in tasks}


def worker(base, n, recipe, smoke, pause_after_primary=False):
    from large_bounds import bounds
    from large_endpoints import make_packing, build_primary, fixed_secondary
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
    cert = bounds(nf, n-nf, cfg.cleaning_interval)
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


def validate(base):
    sys.path.insert(0, str(HERE.parent / "square_residence_20261125"))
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
    history = historical_seconds(tasks)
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
            return statistics.median(durations[n]) if durations[n] else (n*statistics.median(ratios) if ratios else history[n])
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
            estimate_basis="Current same-size median, else measured seconds/wafer. Before first result: H=10 same-size observed wall time; H=3 may require extra cleaning windows. Terminal replay extra.")
        save(output,progress)
        print(f"{len(done)}/{len(tasks)} instances | cells {len(done)*9}/{len(tasks)*9} | failures {len(errors)} | "
              f"active {active} | elapsed {elapsed/60:.1f} min | total ~{(elapsed+eta)/60:.1f} min | remaining ~{eta/60:.1f} min",flush=True)
        if errors:raise RuntimeError(f"See per-case console.log: {errors}")
        if len(done)==len(tasks):break
        if stop_after and time.monotonic()-start>=stop_after:
            return
        time.sleep(3 if not smoke else 1)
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
