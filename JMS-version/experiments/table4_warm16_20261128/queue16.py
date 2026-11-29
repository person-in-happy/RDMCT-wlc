"""Foreground, resumable queue for the six warm-start references and their 24 controls."""
import argparse
from pathlib import Path
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
MATCHED = HERE.parent / "target_matched_20261127"
sys.path.insert(0, str(MATCHED))
import controller as engine
from eta import Job, charged, simulate

sys.path.insert(0, str(HERE))
ROOT = JMS / "results" / HERE.name
CASES = ("n16_h3", "n16_h10")
PAIRS = tuple((case, seed) for seed in (1, 2, 3) for case in CASES)
HEAVY_LANES = 2


def present(path):
    return engine.read(path) if path.is_file() else {}


def immutable(path, data):
    if path.is_file():
        if engine.read(path) != data:
            raise ValueError(f"Registration differs at {path}")
    else:
        engine.save(path, data)


def pair_name(pair):
    return f"{pair[0]}__s{pair[1]}"


def reference_activity(out):
    """Count real workers even if their supervisor exits before the next poll."""
    out = out.resolve()
    drivers, workers = {}, {}
    scripts = {str(HERE/name).casefold() for name in ("warm_reference.py","reference_driver.py")}
    for proc in psutil.process_iter(["cmdline", "name"]):
        args = proc.info["cmdline"] or []
        if not any(a.casefold() in scripts for a in args):
            continue
        if "--worker" in args:
            i = args.index("--worker")
            if len(args) >= i+3:
                folder, token = Path(args[i+1]).resolve(), args[i+2]
                for pair in PAIRS:
                    if folder == out/"references"/pair_name(pair)/pair[0]:
                        workers.setdefault(pair,set()).add(token)
                        break
            continue
        if any(flag not in args for flag in ("--output", "--case", "--seed")):
            continue
        if Path(args[args.index("--output")+1]).resolve() != out:
            continue
        key = args[args.index("--case")+1], int(args[args.index("--seed")+1])
        if key in PAIRS:
            drivers[key] = proc
    return drivers, workers


def reference_load(records, drivers, workers, launches, now):
    reserved = {}
    for pair in PAIRS:
        tokens = set(workers.get(pair, ()))
        record = records[pair]
        if record.get("active"):
            tokens.add(record["active"]["token"])
        launching = now-launches.get(pair_name(pair),{}).get("at",0.) < 8
        slots = max(len(tokens), int(pair in drivers or (launching and record.get("state") != "completed")))
        if slots:
            reserved[pair] = slots
    return reserved


def start_driver(out, pair, base):
    base.mkdir(parents=True, exist_ok=True)
    with (base/"queue.log").open("ab") as log:
        return engine.work_process([HERE/"reference_driver.py","--case",pair[0],"--seed",pair[1],"--output",out],log)


def check_result(folder, result, reference):
    endpoint = (folder / result["endpoint"]).resolve()
    if not endpoint.is_relative_to((folder / "artifacts").resolve()) or engine.sha(endpoint) != result["endpoint_sha256"]:
        raise ValueError(f"Invalid completed endpoint at {folder}")
    meta = engine.io.endpoint(folder, result["endpoint"])
    if (folder.name != engine.cell_name((result["case"], result["method"], result["seed"]))
            or result["reference"] != reference or result["input_sha256"] != reference["input_sha256"]
            or meta["record"]["metrics"] != result["metrics"]
            or result["target_hit"] != (result["metrics"]["cmax"] <= reference["fA_R"] + engine.EPS)
            or result["evaluation_seconds"] != (result["hit_time_seconds"] if result["target_hit"] else reference["T_R"])):
        raise ValueError(f"Inconsistent completed control at {folder}")


def register(out, specs, A_cap, total_cap):
    legacy = engine.read(engine.OUTPUT / "manifest.json")
    programs = legacy["programs"]
    for name, digest in programs.items():
        if engine.sha(JMS.parent / name) != digest:
            raise ValueError(f"Registered comparator dependency changed: {name}")
    immutable(out / "queue_manifest.json", dict(cases=list(CASES), seeds=[1, 2, 3],
        methods=list(engine.TABLE4), A_cap=A_cap, total_cap=total_cap, native_threads=1,
        control_memory_mib=10000, heavy_lanes=HEAVY_LANES, initial_only_lanes=1,
        start_sha256={key: spec["input_sha256"] for key, spec in specs.items()},
        controls_program_sha256=programs,
        warm_program_sha256={name:engine.sha(HERE / name) for name in ("warm_reference.py", "warm_inputs.py")}))


def settle_control(folder, state, ref, paused):
    action = state.get("active")
    if action:
        attempt = folder / "attempts" / action["token"]
        proc = engine.process_for(folder, action)
        ended = present(attempt / "exit.json")
        if ended:
            reason = "returned" if ended["ok"] else "worker_error"
        elif paused or time.time() > action["deadline"] + 12:
            engine.io.stop(proc)
            reason = "pause" if paused else "time_limit"
        elif not proc and time.time() > action["started"] + 12:
            reason = "lost"
        else:
            return
        engine.settle(folder, state, reason, ref)
    if state["status"] != "observing":
        return
    if paused and state.get("until") is not None:
        state.update(observation_left=max(0., state["until"]-time.time()), until=None)
        engine.save(folder/"state.json", state)
    elif not paused:
        if state.get("until") is None:
            state["until"] = time.time()+state["observation_left"]
            engine.save(folder/"state.json", state)
        if time.time() >= state["until"]:
            engine.emit_result(folder, state, ref, "time_limit")


def initial_only(state, spec, reference):
    return (not state.get("endpoint") and not state.get("retries")
            and spec["initial_certificate"]["metrics"]["cmax"] <= reference["fA_R"] + engine.EPS
            and spec["preparation_seconds"] <= reference["T_R"])


def paths(out, pair):
    base = out / "references" / pair_name(pair)
    return base, base / pair[0] / "case.json"


def estimate(out, refs, drivers, states, specs, total_cap, failures, now):
    jobs = []
    for pair in PAIRS:
        if pair in failures:
            continue
        ref = refs.get(pair)
        if not ref:
            _, file = paths(out, pair)
            state = present(file)
            left = max(0., total_cap-charged(state, "elapsed_seconds", now))
            jobs.append(Job(pair_name(pair), pair[0], "reference", left, pair in drivers))
        for method in engine.TABLE4:
            cell = pair[0], method, pair[1]
            c = states.get(cell, {})
            if c.get("status") in ("completed", "failed"):
                continue
            if c.get("status") == "observing":
                until = c.get("until")
                left = c["observation_left"] if until is None else max(0., until-now)
                jobs.append(Job(engine.cell_name(cell), pair[0], "observe", left, True))
                continue
            quick = ref is not None and initial_only(c, specs[pair[0]], ref)
            cap = ref["T_R"] if ref else total_cap
            left = 1. if quick else max(0., cap-charged(c, "spent", now))
            jobs.append(Job(engine.cell_name(cell), "initial" if quick else pair[0], "compare",
                            left, bool(c.get("active")), "" if ref else pair_name(pair)))
    jobs.sort(key=lambda job: job.pool != "reference")
    ends = simulate(jobs, dict(total=HEAVY_LANES+1, references=HEAVY_LANES, original=0, original_heavy=0))
    return max(ends.values(), default=0.)


def control(out):
    from warm_inputs import warm_spec
    from warm_reference import A_CAP, TOTAL_CAP, read_reference
    with engine.controller_lock(out/"queue.lock") as owner:
        if not owner:
            print("The existing warm-start queue owns the foreground run.", flush=True)
            return 0
        specs = {key: warm_spec(key, output=out) for key in CASES}
        register(out, specs, A_CAP, TOTAL_CAP)
        refs, states, failed_refs = {}, {}, {}
        launched = present(out/"reference_launches.json")
        prior = present(out/"status.json").get("elapsed_seconds", 0.)
        began = time.monotonic()
        last_status = 0.
        last_heavy_start = max((record["at"] for record in launched.values()), default=0.)
        paused = False
        pause_sent = set()
        checked_results = set()
        while True:
            try:
                if (out/"pause.request").exists():
                    (out/"pause.request").unlink()
                    paused = True
                now = time.time()
                drivers, workers = reference_activity(out)
                records = {pair: present(paths(out,pair)[1]) for pair in PAIRS}
                reserved = reference_load(records,drivers,workers,launched,now)
                for pair in PAIRS:
                    base, casefile = paths(out, pair)
                    st = records[pair]
                    active = st.get("active")
                    # A driver can die between writing a running ledger and settling its worker.
                    # Reattach under the same reference lock and deadline before opening other slots.
                    if (active and pair not in drivers and pair not in failed_refs and
                            now-launched.get(pair_name(pair),{}).get("at",0.) >= 8):
                        if paused:
                            (base/"pause.request").touch()
                            pause_sent.add(pair)
                        name = pair_name(pair)
                        info = launched.get(name,{})
                        if info.get("adopt_token") == active["token"] and info.get("adoptions",0)>=2:
                            raise RuntimeError(f"Unable to adopt reference worker {name} {active['token']}")
                        drivers[pair] = start_driver(out,pair,base)
                        launched[name] = dict(info, at=now, adopt_token=active["token"],
                            adoptions=1+(info.get("adoptions",0) if info.get("adopt_token")==active["token"] else 0))
                        engine.save(out/"reference_launches.json",launched)
                    if st.get("state") == "failed":
                        failed_refs[pair] = f"reference failed at {casefile}"
                    if pair not in refs and st.get("state") == "completed":
                        ref = read_reference(*pair, output=out)
                        if not ref or ref["input_sha256"] != specs[pair[0]]["input_sha256"]:
                            raise ValueError(f"Completed reference incompatible with common input: {pair}")
                        immutable(out/"targets"/(pair_name(pair)+".json"), ref)
                        refs[pair] = ref
                    if paused and pair in drivers and pair not in refs and pair not in pause_sent:
                        (base/"pause.request").touch()
                        pause_sent.add(pair)
                    if pair not in refs:
                        continue
                    ref = refs[pair]
                    for method in engine.TABLE4:
                        cell = pair[0], method, pair[1]
                        folder = out / "cells" / engine.cell_name(cell)
                        if cell not in states:
                            spec = dict(specs[pair[0]], method=method, seed=pair[1], training_seed=1,
                                        reference=ref, budget_seconds=ref["T_R"], handoff_seconds=A_CAP,
                                        spbs_seconds=60., memory_mib=10000)
                            immutable(folder/"spec.json", spec)
                            states[cell] = present(folder/"state.json")
                            if not states[cell]:
                                states[cell] = dict(status="queued", active=None, spent=spec["preparation_seconds"],
                                                    endpoint=None, retries=0)
                                engine.save(folder/"state.json", states[cell])
                        c = states[cell]
                        if cell in checked_results:
                            continue
                        if (folder/"result.json").exists():
                            check_result(folder, engine.read(folder/"result.json"), ref)
                            c.update(status="completed", active=None)
                            engine.save(folder/"state.json", c)
                            checked_results.add(cell)
                        else:
                            settle_control(folder, c, ref, paused)
                heavy = sum(reserved.values())
                quick = 0
                for (key, _, seed), c in states.items():
                    if c.get("active"):
                        if initial_only(c, specs[key], refs[key,seed]):
                            quick += 1
                        else:
                            heavy += 1
                if not paused:
                    # Let memory usage become visible before admitting a second model.
                    new_heavy = now-last_heavy_start < 8
                    for pair in PAIRS:
                        if new_heavy or pair in refs or pair in reserved or pair in failed_refs or heavy >= HEAVY_LANES:
                            continue
                        name = pair_name(pair)
                        info = launched.get(name, {})
                        if now-info.get("at",0.) < 8:
                            continue
                        base, casefile = paths(out, pair)
                        revision = casefile.stat().st_mtime_ns if casefile.exists() else 0
                        repeats = info.get("repeats",0) if info.get("progress") == revision else 0
                        if repeats >= 2:
                            failed_refs[pair] = f"reference exited repeatedly without progress; inspect {base/'queue.log'}"
                            continue
                        if psutil.virtual_memory().available < 11.5 * engine.GIB:
                            continue
                        drivers[pair] = start_driver(out,pair,base)
                        reserved[pair] = 1
                        launched[name] = dict(at=now, launches=info.get("launches",0)+1,
                                              progress=revision, repeats=repeats+1)
                        engine.save(out/"reference_launches.json", launched)
                        heavy += 1
                        new_heavy = True
                        last_heavy_start = now
                        break
                    for cell, c in states.items():
                        if c["status"] != "queued":
                            continue
                        key, method, seed = cell
                        ref = refs[key,seed]
                        light = initial_only(c, specs[key], ref)
                        if light:
                            if quick or psutil.virtual_memory().available < 2 * engine.GIB:
                                continue
                            quick += 1
                        else:
                            if new_heavy or heavy >= HEAVY_LANES or psutil.virtual_memory().available < 10.5*engine.GIB:
                                continue
                            heavy += 1
                            new_heavy = True
                            last_heavy_start = now
                        engine.launch(out/"cells"/engine.cell_name(cell), c, ref)
                done = len(checked_results)
                failures = {engine.cell_name(k): v.get("error","failure") for k,v in states.items() if v["status"]=="failed"}
                failures.update({pair_name(k):v for k,v in failed_refs.items()})
                finished = all(p in refs or p in failed_refs for p in PAIRS) and all(
                    c["status"] == "failed" or cell in checked_results for cell,c in states.items())
                mode = ("paused" if paused and not reserved else "pausing" if paused else
                        ("failed" if failures else "finished") if finished else "running")
                if time.monotonic()-last_status >= 4 or mode in ("paused","finished","failed"):
                    eta = estimate(out, refs, reserved, states, specs, TOTAL_CAP, failed_refs, now)
                    elapsed = prior + time.monotonic()-began
                    snapshot = dict(mode=mode, updated=engine.timestamp(now), completed=done, comparator_expected=24,
                        refs_ready=len(refs), refs_expected=6, failures=failures,
                        active_new_references=[pair_name(p) for p in drivers],
                        reference_slots={pair_name(p):n for p,n in reserved.items()},
                        reference_worker_tokens={pair_name(p):sorted(t) for p,t in workers.items()},
                        active=[engine.cell_name(k) for k,c in states.items() if c.get("active")],
                        elapsed_seconds=elapsed, estimated_remaining_seconds=eta, estimated_total_seconds=elapsed+eta,
                        planned_finish=engine.timestamp(now+eta) if mode=="running" else None,
                        basis="Unreleased references and controls use 600 s; released controls use paired T_R. "
                              "Shared initial hits use one second of dispatch per job. Two heavy lanes; admission depends on RAM.")
                    engine.save(out/"status.json", snapshot)
                    print(f"{snapshot['updated']} {mode} | refs {len(refs)}/6 | controls {done}/24 | "
                          f"errors {len(failures)} | active {snapshot['active_new_references']+snapshot['active']} | "
                          f"elapsed {engine.duration(elapsed)} total~{engine.duration(elapsed+eta)} "
                          f"remaining~{engine.duration(eta)}", flush=True)
                    last_status=time.monotonic()
                if mode in ("paused","finished","failed"):
                    if mode == "paused":
                        for pair in pause_sent:
                            (paths(out,pair)[0]/"pause.request").unlink(missing_ok=True)
                    return 130 if paused else int(bool(failures))
                time.sleep(0.8)
            except KeyboardInterrupt:
                paused = True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT)
    args = parser.parse_args()
    from reference_driver import file_retries
    import runner
    with file_retries(engine, runner):
        raise SystemExit(control(args.output.resolve()))
