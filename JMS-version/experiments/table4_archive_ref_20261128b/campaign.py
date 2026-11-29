"""Run historical-start RL-DMCT against four independently initialized baselines."""
import json
import os
from pathlib import Path
import sys
import time

import psutil
from archive_inputs import CASES, HERE, JMS, OUTPUT, archive_spec, prepare
from archive_reference import read_reference
import queue16 as previous
import controller as engine
from initials import initial_certificate
from reference_driver import file_retries
from runner import BUDGETS

PAIRS = [(case,seed) for seed in (1,2,3) for case in CASES]
REF_SCRIPT = HERE / "archive_reference.py"
present = previous.present
immutable = previous.immutable
name = previous.pair_name


def base_spec(case):
    spec = engine.case_spec(case)
    cert = initial_certificate(case,engine.OUTPUT)
    if engine.sha(JMS / spec["start_schedule"]) != cert["input_sha256"]:
        raise ValueError(f"Basic input differs for {case}")
    return dict(spec,initial_certificate=cert)


def activity():
    drivers, workers = set(), set()
    for proc in psutil.process_iter(["cmdline","name"]):
        args = proc.info["cmdline"] or []
        if proc.info["name"] != "python.exe" or not any(str(REF_SCRIPT).lower() == v.lower() for v in args):
            continue
        if "--worker" in args:
            folder = Path(args[args.index("--worker")+1]).resolve()
            if folder.is_relative_to(OUTPUT/"references"):
                workers.add(folder.parent.name)
        elif "--case" in args and "--seed" in args and "--output" in args:
            if Path(args[args.index("--output")+1]).resolve() == OUTPUT:
                drivers.add(name((args[args.index("--case")+1],int(args[args.index("--seed")+1]))))
    return drivers,workers


def start_ref(pair):
    directory = OUTPUT/"references"/name(pair)
    directory.mkdir(parents=True,exist_ok=True)
    with (directory/"queue.log").open("ab") as log:
        return engine.work_process([REF_SCRIPT,"--case",pair[0],"--seed",pair[1],"--output",OUTPUT],log)


def register_control(cell,ref,base):
    case,method,seed = cell
    folder = OUTPUT/"cells"/engine.cell_name(cell)
    spec = dict(base, method=method, seed=seed, training_seed=1, reference=ref,
                budget_seconds=ref["T_R"], handoff_seconds=ref["registered_latest_handoff_seconds"],
                spbs_seconds=60.,memory_mib=10000)
    immutable(folder/"spec.json",spec)
    state = present(folder/"state.json")
    if state:
        return state
    cert = spec["initial_certificate"]
    if spec["preparation_seconds"] > ref["T_R"]:
        raise ValueError(f"Baseline has no certified schedule within its budget at {folder}")
    # The standard worker starts from its basic schedule. Preserve its already-certified
    # incumbent at preparation time for deadlines reached while the model is being built.
    pointer = "artifacts/basic_input/endpoint.json"
    schedule = folder/Path(pointer).parent/"schedule.json.gz"
    engine.save(schedule,engine.read(JMS/spec["start_schedule"]))
    record = dict(valid=True,stage=method,method=method,metrics=cert["metrics"],
                  target_hit=False,stop_reason="certified_basic_start",original_rows_checked=cert["original_rows"],
                  best_verified_time_seconds=spec["preparation_seconds"],
                  native_validation=dict(valid=True,checked_original_rows=cert["original_rows"],shared_input_certificate=cert))
    engine.save(folder/pointer,dict(key=folder.name,record=record,hashes={schedule.name:engine.sha(schedule)}))
    state = dict(status="queued",active=None,spent=spec["preparation_seconds"],endpoint=None,retries=0,
                 initial_endpoint=pointer)
    engine.save(folder/"state.json",state)
    return state


def check_finished(folder, result, ref, base):
    record = engine.io.endpoint(folder,result["endpoint"])["record"]
    if (result["reference"] != ref or result["input_sha256"] != base["input_sha256"]
            or result["endpoint_sha256"] != engine.sha(folder/result["endpoint"])
            or result["metrics"] != record["metrics"]
            or result["target_hit"] != (result["metrics"]["cmax"] <= ref["fA_R"]+engine.EPS)):
        raise ValueError(f"Completed result is inconsistent at {folder}")


def run():
    with engine.controller_lock(OUTPUT/"campaign.lock") as owner:
        if not owner:
            return
        archive = {case: prepare(case) for case in CASES}
        base = {case: base_spec(case) for case in CASES}
        frozen = engine.read(engine.OUTPUT/"manifest.json")
        if any(engine.sha(JMS.parent/path)!=digest for path,digest in frozen["programs"].items()):
            raise ValueError("Comparator software changed")
        immutable(OUTPUT/"campaign_manifest.json",dict(cases=list(CASES),seeds=[1,2,3],methods=list(engine.TABLE4),
            archive_inputs={k:s["input_sha256"] for k,s in archive.items()},
            baseline_inputs={k:s["input_sha256"] for k,s in base.items()},heavy_slots=2,small_slots=3,
            native_threads=1,frozen_controls=frozen["programs"],
            reference_programs={p.name:engine.sha(p) for p in (REF_SCRIPT,HERE/"archive_inputs.py",
                HERE.parent/"table4_warm16_20261128/warm_reference.py",HERE.parent/"table4_warm16_20261128/warm_inputs.py")}))
        refs,states,finished,failures = {},{},set(),{}
        launched = present(OUTPUT/"launches.json")
        prior = present(OUTPUT/"status.json").get("elapsed_seconds",0.)
        begin = time.monotonic()
        previous_update = 0
        while True:
            now = time.time()
            drivers,workers = activity()
            paused = (OUTPUT/"pause.request").exists()
            busy = set(drivers)|workers
            for pair in PAIRS:
                key = name(pair)
                root = OUTPUT/"references"/key
                state = present(root/pair[0]/"case.json")
                if state.get("state")=="failed":
                    failures[key]="reference failed"
                if state.get("active") or (state.get("state")!="completed" and now-launched.get(key,0)<8):
                    busy.add(key)
                if state.get("active") and key not in drivers and now-launched.get(key,0)>8:
                    start_ref(pair); launched[key]=now; engine.save(OUTPUT/"launches.json",launched)
                    busy.add(key)
                if paused and key in busy:
                    (root/"pause.request").touch()
                if pair not in refs and state.get("state")=="completed":
                    ref = read_reference(*pair,output=OUTPUT)
                    if ref["input_sha256"] != archive[pair[0]]["input_sha256"]:
                        raise ValueError(f"Wrong reference start at {root}")
                    immutable(OUTPUT/"targets"/(key+".json"),ref)
                    refs[pair]=ref
                if pair not in refs:
                    continue
                for method in engine.TABLE4:
                    cell = pair[0],method,pair[1]
                    if cell in finished:
                        continue
                    folder = OUTPUT/"cells"/engine.cell_name(cell)
                    if cell not in states:
                        states[cell]=register_control(cell,refs[pair],base[pair[0]])
                    state = states[cell]
                    if (folder/"result.json").exists():
                        check_finished(folder,engine.read(folder/"result.json"),refs[pair],base[pair[0]])
                        state.update(status="completed",active=None)
                        finished.add(cell)
                        continue
                    a = state.get("active")
                    if a and now>=a["deadline"] and not state.get("endpoint"):
                        state["endpoint"]=state["initial_endpoint"]
                    previous.settle_control(folder,state,refs[pair],paused)
                    if state["status"]=="failed":
                        failures[folder.name]=state["error"]
            active = [cell for cell,state in states.items() if state.get("active")]
            heavy = sum(k.startswith("n16_") for k in busy)+sum(c[0].startswith("n16_") for c in active)
            small = len(busy)+len(active)-heavy
            if not paused and not failures:
                for pair in PAIRS:
                    key=name(pair); big=pair[0].startswith("n16_")
                    if (pair in refs or key in busy or (big and heavy>=2) or (not big and small>=3)
                            or (big and psutil.virtual_memory().available < 10.5*engine.GIB)):
                        continue
                    start_ref(pair); busy.add(key); launched[key]=now;engine.save(OUTPUT/"launches.json",launched)
                    heavy+=big;small+=not big
                for cell,state in states.items():
                    big=cell[0].startswith("n16_")
                    if (state["status"]!="queued" or cell in finished or (big and heavy>=2)
                            or (not big and small>=3) or (big and psutil.virtual_memory().available < 10.5*engine.GIB)):
                        continue
                    engine.launch(OUTPUT/"cells"/engine.cell_name(cell),state,refs[cell[0],cell[2]])
                    active.append(cell);heavy+=big;small+=not big
            terminal = len(finished)==60 or bool(failures and not active and not busy) or (paused and not active and not busy)
            if terminal or time.monotonic()-previous_update>=4:
                elapsed=prior+time.monotonic()-begin
                left={True:0.,False:0.}
                for pair in PAIRS:
                    big=pair[0].startswith("n16_");ref=refs.get(pair)
                    cap=ref["T_R"] if ref else 245. if big else 1.
                    if not ref:
                        st=present(OUTPUT/"references"/name(pair)/pair[0]/"case.json")
                        left[big]+=max(0.,cap-previous.charged(st,"elapsed_seconds",now))
                    for method in engine.TABLE4:
                        c=pair[0],method,pair[1]
                        if c not in finished:
                            left[big]+=max(0.,cap-previous.charged(states.get(c,{}),"spent",now))
                eta=max(left[True]/2,left[False]/3)
                mode="finished" if len(finished)==60 else "failed" if failures else "paused" if paused and terminal else "running"
                snapshot=dict(mode=mode,updated=engine.timestamp(now),references=len(refs),completed=len(finished),
                      failures=failures,refs_expected=15,controls_expected=60,active_references=sorted(busy),
                      active=[engine.cell_name(c) for c in active],elapsed_seconds=elapsed,
                      estimated_total_seconds=elapsed+eta,remaining_seconds=eta,estimated_finish=engine.timestamp(now+eta),
                      basis="2 large and 3 small slots. Prior 16-wafer RL-DMCT averaged about 245 s. "
                            "Use actual paired caps as released. Earlier hits, scheduling and available RAM affect wall time.")
                engine.save(OUTPUT/"status.json",snapshot)
                print(f"{snapshot['updated']} {mode}: {len(refs)}/15 references, {len(finished)}/60 controls, "
                      f"{len(failures)} failures, elapsed {elapsed/60:.1f} min, remaining ~{eta/60:.1f} min.",flush=True)
                previous_update=time.monotonic()
            if terminal:
                if paused: (OUTPUT/"pause.request").unlink(missing_ok=True)
                return int(bool(failures))
            time.sleep(.4)


if __name__=="__main__":
    with file_retries(engine,sys.modules["runner"]):
        raise SystemExit(run())
