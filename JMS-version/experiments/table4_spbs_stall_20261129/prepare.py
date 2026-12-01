"""Reconstruct the Table 4 inputs from inventories and the five SPBS neighborhoods."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch
import uuid

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUTPUT = JMS / "results" / HERE.name
LEX = HERE.parent / "lex_campaign_20261127"
CASES = ("n2_h3", "n16_h3", "n4_h3", "n8_h3", "n16_h10")
SEEDS = (1, 2, 3)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def store(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf8")
    for attempt in range(12):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 11:
                raise
            time.sleep(.02 * (attempt + 1))


def folder_for(case, seed, output):
    if case not in CASES or seed not in SEEDS:
        raise ValueError((case, seed))
    return output / "inputs" / f"{case}__s{seed}"


def prepared_spec(case, seed, output=OUTPUT):
    folder = folder_for(case, seed, Path(output))
    spec = read(folder / "spec.json")
    cert = spec["initial_certificate"]
    if (spec["key"] != case or spec["seed"] != seed or not cert["certified"]
            or not cert["full_original_domain"] or cert["original_rows"] <= 0
            or spec["input_sha256"] != digest(JMS / spec["start_schedule"])
            or cert["input_sha256"] != spec["input_sha256"]
            or digest(JMS / spec["preparation"]) != spec["preparation_sha256"]
            or digest(Path(output) / cert["record"]) != cert["native_record_sha256"]
            or digest((Path(output) / cert["record"]).with_name("assignment.json.gz")) != cert["assignment_sha256"]):
        raise ValueError(f"Unverified/changed structured input {case}/{seed}")
    return spec


def prepare(case, seed, output):
    import importlib.util
    sys.path[:0] = [str(LEX), str(HERE.parent / "table4_comparators_20261127")]
    import inputs
    import prepare_inputs
    from runner import controller_lock
    from campaign_audit import audit_schedule
    from native_audit import verify_cell
    module_spec = importlib.util.spec_from_file_location("structured_lex_solver", LEX / "solver.py")
    lex = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(lex)
    folder = folder_for(case, seed, output)
    base_folder = output / "inputs" / "base" / case
    locate_base = lambda key: output / "inputs" / "base" / key
    with controller_lock(folder / "prepare.lock") as owner:
        if not owner:
            return
        if (folder / "spec.json").exists():
            prepared_spec(case, seed, output)
            return
        with patch.object(inputs, "input_folder", locate_base), patch.object(prepare_inputs, "input_folder", locate_base):
            while True:
                with controller_lock(base_folder / "base.lock") as base_owner:
                    if base_owner:
                        if not (base_folder / "preparation.json").exists():
                            prepare_inputs.decoder.linprog = prepare_inputs.linprog_one_thread
                            prepare_inputs.prepare(case)
                        base = inputs.case_spec(case)
                        break
                time.sleep(.5)
        construction = read(base_folder / "preparation.json")
        baseline = read(JMS / base["start_schedule"])
        input_file = folder / "schedule.json"
        prep_path = folder / "preparation.json"
        model_path = HERE.parent / "terminal_unload_20261125" / "extended_model.py"
        identity = dict(case=case, seed=seed, budget_s=60., fresh_base_sha256=base["input_sha256"],
                        source_config_sha256=construction["source_sha256"], spbs_sha256=digest(LEX / "solver.py"),
                        model_sha256=digest(model_path))
        if not prep_path.exists():
            resume_file = folder / "spbs_checkpoint.json"
            previous = read(resume_file) if resume_file.exists() else None
            if previous and previous["identity"] != identity:
                raise ValueError("Incompatible SPBS checkpoint")
            heartbeat_path = folder / "spbs_clock.json"
            clock = read(heartbeat_path) if heartbeat_path.exists() else {"elapsed": 0.}
            if "identity" in clock and clock["identity"] != identity:
                raise ValueError("Incompatible SPBS clock")
            spent = max(clock["elapsed"], (previous or {}).get("used_s", 0.))
            start = time.monotonic()
            elapsed = lambda: spent + time.monotonic() - start
            stop = threading.Event()
            def heartbeat():
                while not stop.wait(1):
                    store(heartbeat_path, dict(identity=identity, elapsed=elapsed()))
            ticker = threading.Thread(target=heartbeat, daemon=True)
            origin = previous["schedule"] if previous else baseline
            completed_trace = previous["trace"] if previous else []
            def checkpoint(record, schedule, assignment):
                store(resume_file, dict(identity=identity, used_s=elapsed(), trace=completed_trace+record["spbs"],
                                        schedule=schedule))
            params = dict(base, seed=seed, spbs_seconds=max(0.,60.-spent), memory_mib=6500)
            archive = lex.Archive("A", origin, None, params, checkpoint)
            ticker.start()
            try:
                if spent < 60:
                    lex._spbs(archive, start+60.-spent)
            finally:
                stop.set()
                ticker.join()
                store(heartbeat_path, dict(identity=identity, elapsed=elapsed()))
            duration = elapsed()
            schedule = dict(archive.best[0], config=base["config"])
            score = audit_schedule(schedule, case)
            store(input_file, schedule)
            plan = lex.capacity(lex.Config(**base["config"]), score["cmax"])
            store(prep_path, dict(identity=identity, selected=construction["selected"], base=base["preparation"],
                    base_score=base["start_score"], base_seconds=base["preparation_seconds"], spbs_seconds=duration,
                    preparation_seconds=base["preparation_seconds"] + duration, start_score=score,
                    input_sha256=digest(input_file), capacity=plan, fresh_base=True, archive_warm_start=False,
                    trace=completed_trace+archive.details["spbs"], completed_levels_in_last_attempt=len(archive.details["spbs"]),
                    spbs_preparation_status=archive.details.get("spbs_preparation_status")))
        prep = read(prep_path)
        if prep["identity"] != identity or digest(input_file) != prep["input_sha256"]:
            raise ValueError("Changed SPBS input")
        began = time.monotonic()
        audit = verify_cell(folder, case, "structured_start", seed, input_file, prep["start_score"], spec=base)
        verify_file = folder / audit["record"]
        native = read(verify_file)
        cert = dict(case=case, seed=seed, certified=audit["valid"], full_original_domain=native["full_original_domain"],
                    input_sha256=prep["input_sha256"], model_sha256=identity["model_sha256"], original_rows=audit["checked_original_rows"],
                    record=verify_file.relative_to(output).as_posix(), native_record_sha256=digest(verify_file),
                    assignment_sha256=native["assignment_sha256"], metrics=prep["start_score"],
                    source=input_file.relative_to(JMS).as_posix(), physical_checks=prep["start_score"]["physical_checks"],
                    native_audit_seconds=time.monotonic()-began, preparation_seconds=prep["preparation_seconds"],
                    preparation_sha256=digest(prep_path))
        store(folder / "certificate.json", cert)
        final = dict(base, seed=seed, start_schedule=cert["source"], input_sha256=cert["input_sha256"],
                     preparation=prep_path.relative_to(JMS).as_posix(), preparation_sha256=cert["preparation_sha256"],
                     preparation_seconds=prep["preparation_seconds"], capacity=prep["capacity"],
                     start_score=prep["start_score"], initial_certificate=cert, spbs_seconds=0.)
        store(folder / "spec.json", final)
        prepared_spec(case, seed, output)


def supervise(output, jobs):
    import psutil
    sys.path.insert(0, str(LEX))
    from runner import controller_lock
    cells = [(case, seed) for seed in SEEDS for case in CASES]
    history = {}
    fail = set()
    active = {}
    launched = time.monotonic()
    def estimate(case):
        return history.get(case, 78 if case.startswith("n16") else 60)
    with controller_lock(output / "inputs" / "controller.lock") as owner:
        if not owner:
            print("Existing visible preparation controller owns inputs/controller.lock.", flush=True)
            return 0
        while True:
            done = [cell for cell in cells if (folder_for(*cell, output) / "spec.json").exists()]
            for cell, (proc, stream, began) in list(active.items()):
                if proc.poll() is None: continue
                stream.close()
                del active[cell]
                if proc.returncode: fail.add(cell)
                elif cell in done: history[cell[0]]=time.monotonic()-began
            pending = [x for x in cells if x not in done and x not in active and x not in fail]
            for cell in pending[:]:
                if len(active) >= jobs: break
                if active and psutil.virtual_memory().available < (10 if cell[0].startswith("n16") else 5)*2**30:
                    continue
                # One unrestricted 16-wafer native audit at a time.
                if cell[0].startswith("n16") and any(k[0].startswith("n16") for k in active):
                    continue
                path = folder_for(*cell, output)
                path.mkdir(parents=True, exist_ok=True)
                stream = (path / "prepare.log").open("a", encoding="utf8")
                proc = subprocess.Popen([sys.executable, "-B", "-u", "-X", "utf8", str(Path(__file__).resolve()),
                                         "--case",cell[0],"--seed",str(cell[1]),"--output",str(output)],stdout=stream, stderr=subprocess.STDOUT)
                active[cell] = (proc, stream, time.monotonic())
                pending.remove(cell)
            wall=time.monotonic()-launched
            remaining = [max(1.,estimate(k[0])-(time.monotonic()-v[2])) for k,v in active.items()]
            lanes=sorted(remaining+[0.]*(jobs-len(active)))
            for c,_ in pending:
                lanes[0]+=estimate(c); lanes.sort()
            eta=max(lanes)
            status=dict(completed=len(done),failed=len(fail),errors=sorted(fail),total=len(cells),
                        workers={f"{c}__s{s}":v[0].pid for (c,s),v in active.items()},wall_s=wall,
                        estimated_remaining_s=eta,estimated_total_s=wall+eta,concurrency=jobs,
                        basis="60 s SPBS plus historical original validation, then same-size observed per-cell durations. Large audits serialized.")
            store(output/"inputs"/"status.json",status)
            print(f"Inputs {len(done)}/15, failed {len(fail)}, active {list(status['workers'])}, elapsed {wall:.0f}s, "
                  f"estimated total {wall+eta:.0f}s, remaining {eta:.0f}s",flush=True)
            if not pending and not active: return int(bool(fail))
            time.sleep(4)


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--seed", choices=SEEDS,type=int)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--jobs", type=int, choices=(1,2),default=2)
    args=parser.parse_args()
    if args.case:
        prepare(args.case,args.seed,args.output.resolve())
    else:
        sys.exit(supervise(args.output.resolve(),args.jobs))
