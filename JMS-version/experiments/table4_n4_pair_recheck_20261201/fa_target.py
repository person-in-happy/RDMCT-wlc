"""Run the four-wafer makespan comparator to the first verified target or paired wall limit."""
import argparse
import math
from pathlib import Path
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
EXPERIMENTS = HERE.parent
sys.path[:0] = [str(EXPERIMENTS / name) for name in (
    "table4_spbs_300s_20261129", "table4_equal_start_20261129",
    "lex_campaign_20261127", "target_matched_20261127")]
from prepare import JMS, OUTPUT as FROZEN, prepared_spec
from worker import EPS, read, save, save_pointer, sha
from runner import controller_lock

CASE = "n4_h3"
METHOD = "fa_only"


def run(output, seed):
    folder = output / "cells" / f"{CASE}__{METHOD}__s{seed}"
    with controller_lock(folder / "worker.lock") as owner:
        if not owner:
            print("Active worker owns this cell.", flush=True)
            return
        target_path = output / "targets" / f"{CASE}__s{seed}.json"
        ref = read(target_path)
        spec = prepared_spec(CASE, seed, output)
        reference_root = output / "references" / f"{CASE}__s{seed}" / CASE
        endpoint = Path(ref["endpoint"]).resolve()
        if (ref["case"] != CASE or ref["seed"] != seed or ref["status"] != "ready"
                or not endpoint.is_relative_to(reference_root) or sha(endpoint) != ref["endpoint_sha256"]
                or not math.isclose(read(endpoint)["record"]["metrics"]["cmax"], ref["fA_R"], abs_tol=1e-9, rel_tol=0)
                or ref["input_sha256"] != spec["input_sha256"]
                or prepared_spec(CASE, seed, FROZEN)["input_sha256"] != spec["input_sha256"]):
            raise ValueError("The new full-method endpoint and the frozen paired SPBS input do not match.")
        run_cell(folder, seed, ref, spec, sha(target_path))


def run_cell(folder, seed, ref, spec, target_hash):
    cap, target, prep = (float(value) for value in
                         (ref["T_R"], ref["fA_R"], spec["preparation_seconds"]))
    if not all(map(math.isfinite, (cap, target, prep))) or not 0 <= prep <= cap or prep != ref["preparation_seconds"]:
        raise ValueError("Incompatible reference time or shared preparation charge.")
    identity = dict(case=CASE, seed=seed, method=METHOD, source_sha256=spec["input_sha256"],
                    reference_sha256=target_hash, program_sha256=sha(Path(__file__)),
                    native_program_sha256={p: sha(EXPERIMENTS / p) for p in (
                        "target_matched_20261127/target_methods.py", "target_matched_20261127/target_native.py",
                        "target_matched_20261127/ablation.py", "table4_comparators_20261127/single_objective.py",
                        "lex_campaign_20261127/solver.py", "component_gap_restore_20261119/component.py")})
    result_path, pointer, clock = (folder / name for name in ("result.json", "latest.json", "clock.json"))
    if result_path.exists():
        done = read(result_path)
        if (any(done.get(k) != v for k, v in identity.items())
                or sha(JMS / done["schedule"]) != done["schedule_sha256"]):
            raise ValueError("An incompatible completed endpoint occupies this cell.")
        print(f"Verified completed seed {seed}.", flush=True)
        return
    initial = read(JMS / spec["start_schedule"])
    cert = spec["initial_certificate"]
    if (sha(JMS / spec["start_schedule"]) != cert["input_sha256"] or not cert["certified"]
            or cert["original_rows"] <= 0 or cert["physical_checks"] <= 0):
        raise ValueError("Missing original-row or physical certificate for the shared SPBS start.")
    native_initial = dict(valid=True, checked_original_rows=cert["original_rows"], shared_input_certificate=cert)
    initial_record = dict(stage="start", valid=True, method=METHOD, metrics=cert["metrics"],
                          native_validation=native_initial, best_verified_time_seconds=prep)
    record, schedule, assignment = initial_record, initial, None
    prior = prep
    if clock.exists():
        status = read(clock)
        if status["identity"] != identity:
            raise ValueError("Incompatible elapsed-time ledger.")
        prior = max(prior, status["used_s"])
    if pointer.exists():
        cp = read(pointer)
        record = cp["record"]
        if record["identity"] != identity:
            raise ValueError("Incompatible schedule checkpoint.")
        prior = max(prior, cp["elapsed_s"])
        if cp["data"]:
            schedule = read(folder / cp["data"])
        if cp["assignment"]:
            assignment = read(folder / cp["assignment"])
    began = time.monotonic()
    deadline = began + max(0., cap - prior)
    def elapsed():
        return min(cap, prior + time.monotonic() - began)
    def publish(rec, doc, values):
        nonlocal record, schedule, assignment
        rec = dict(rec, identity=identity)
        if not rec.get("native_validation") and doc == initial:
            rec.update(native_validation=native_initial, best_verified_time_seconds=prep)
        if not rec.get("native_validation"):
            return
        record, schedule, assignment = rec, doc, values
        save_pointer(folder, rec, doc, values, initial, elapsed())

    stopped = threading.Event()
    def tick():
        used = elapsed()
        save(clock, dict(identity=identity, used_s=used, remaining_budget_s=max(0.,cap-used),
                         phase="fa_target_or_wall", estimate_basis="paired full-method time limit"))
    def heartbeat():
        next_print = time.monotonic() + 15.
        while not stopped.wait(.5):
            tick()
            if time.monotonic() >= next_print:
                print(f"seed {seed}: elapsed {elapsed():.1f}/{cap:.1f} s, up to {cap-elapsed():.1f} s left", flush=True)
                next_print = time.monotonic() + 15.

    print(f"seed {seed}: paired target {target:.9f} s; {prior:.2f} s charged, budget {cap:.2f} s", flush=True)
    tick()
    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        # The registered input becomes available at the measured preparation time.
        # Recover that first hit even if the process previously exited before importing SCIP.
        if cert["metrics"]["cmax"] <= target + EPS:
            rec = dict(initial_record, target_hit=True, initial_hit=True, hit_time_seconds=prep,
                       reference_fA=target, time_limit_seconds=cap, target_tolerance=EPS,
                       hit_source="shared_certified_initial", stop_reason="initial_hit")
            publish(rec, initial, None)
        elif not record.get("target_hit") and elapsed() < cap:
            # The audited target observer sees candidate schedules before SCIP pool/tie filtering.
            # It validates physical events and original rows before interrupting the native solve.
            import target_methods
            spec = dict(spec, seed=seed, training_seed=1, memory_mib=10000, spbs_seconds=0.,
                        reference=dict(fA_R=target, T_R=cap), budget_seconds=cap,
                        resume_record=record if record.get("stage") != "start" else None)
            spec["elapsed_seconds"] = elapsed()
            rec, doc, values = target_methods.run(METHOD, schedule, assignment, spec, deadline, publish)
            if rec.get("target_hit"):
                publish(rec, doc, values)
            elif rec["stop_reason"] != "time_limit" and time.monotonic() < deadline - .05:
                raise RuntimeError(f"Native search stopped before either endpoint: {rec['stop_reason']}, "
                                   f"{rec.get('search_stop_reason')}.")
            elif time.monotonic() < deadline:
                stopped.wait(max(0., deadline - time.monotonic()))
        hit = bool(record.get("target_hit"))
        at = float(record["hit_time_seconds"]) if hit else cap
        if (hit != (record["metrics"]["cmax"] <= target + EPS) or at > cap + 1e-8
                or at < prep - 1e-8 or not record.get("native_validation", {}).get("valid")):
            raise ValueError("Inconsistent stop time, objective, or validation record.")
        if not pointer.exists():
            publish(record, schedule, assignment)
        schedule_path = JMS / spec["start_schedule"]
        if schedule != initial:
            schedule_path = folder / "endpoint.json.gz"
            save(schedule_path, schedule)
        result = dict(identity, f_A=record["metrics"]["cmax"], f_B=record["metrics"]["secondary"],
                      stop=record["stop_reason"] if hit else "paired_wall_limit",
                      charged_s=at, limit_s=cap, reference_fA=target,
                      hit_time_seconds=at if hit else None, hit_source=record.get("hit_source"),
                      target_tolerance=EPS, common_preparation_s=prep, start_f_A=cert["metrics"]["cmax"],
                      start_f_B=cert["metrics"]["secondary"], native_validation=record["native_validation"],
                      schedule=schedule_path.relative_to(JMS).as_posix(), schedule_sha256=sha(schedule_path))
        save(result_path, result)
        print(f"seed {seed}: {result['stop']}, fA={result['f_A']:.6f}, "
              f"fB={result['f_B']:.6f}, t={at:.3f} s", flush=True)
    finally:
        stopped.set()
        thread.join()
        tick()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seed", type=int, required=True, choices=(1, 2, 3))
    args = parser.parse_args()
    run(args.output.resolve(), args.seed)
