"""Resume the two seed-2 E6 controls, keeping the original worker and its clock."""
import math
from pathlib import Path
import statistics
import sys
import time
from types import SimpleNamespace

import run


def preserve(path, archive):
    target = archive / path.name
    raw = path.read_bytes()
    if target.exists():
        if target.read_bytes() != raw:
            raise ValueError(f"Original checkpoint copy differs at {target}")
    else:
        with target.open("xb") as stream:
            stream.write(raw)


def restore_progress(folder):
    """Use the saved clock when a failed finalization left a 'preparing' heartbeat."""
    state = run.read(folder / "primary/primary_state.json")
    archive = folder / "primary" / f"reopened_after_attempt_{state['attempt']:04d}"
    live = folder / "live.json"
    if (folder / "result.json").exists() or not (archive / "receipt.json").is_file():
        return
    receipt = run.read(archive / "receipt.json")
    elapsed = float(run.read(folder / "request.json")["cap_s"]) - receipt["remaining_optimization_wall_s"]
    if state["status"] == "ready" and run.read(live)["charged_s"] < elapsed:
        preserve(live, archive)
        run.write(live, dict(phase="A checkpoint", charged_s=elapsed, pid=None,
                             timestamp=time.time(), source=str(archive / "receipt.json")))


def reopen_native_timeout(folder):
    primary = folder / "primary"
    state_path = primary / "primary_state.json"
    state = run.read(state_path)
    if (folder / "result.json").exists() or state["status"] != "time_limit":
        return
    identity = state["identity"]
    remaining = identity["budget_s"] - state["used_s"]
    if remaining <= .05:
        return
    clock = run.read(primary / "solver_clock.json")
    attempts = sorted(primary.glob("attempt_*/dispatch.json"))
    dispatches = [run.read(path) for path in attempts]
    cap = float(run.read(folder / "request.json")["cap_s"])
    if not (identity["case"] == "E6" and identity["seed"] == 2 and identity["arm"] in ("scip","no_spbs")
            and folder.name == run.cell_id(identity["case"], identity["seed"], identity["arm"])
            and state["native_status"] == dispatches[-1]["native_status"] == "timelimit"
            and 0 < remaining < cap and len(attempts) == state["attempt"]
            and clock == {"attempt":state["attempt"], "used_s":state["used_s"]}
            and math.isclose(sum(d["optimization_wall_s"] for d in dispatches),
                             state["used_s"], abs_tol=1e-6, rel_tol=0)
            and run.digest(Path(state["schedule_path"])) == state["schedule_sha256"]
            and run.digest(run.HERE / "primary.py") == identity["source_sha256"]):
        raise ValueError("Inconsistent evidence for a premature native timeout")
    archive = primary / f"reopened_after_attempt_{state['attempt']:04d}"
    archive.mkdir(exist_ok=True)
    preserve(state_path, archive)
    preserve(primary / "solver_clock.json", archive)
    run.immutable(archive / "receipt.json", dict(
        checkpoint_sha256=run.digest(archive / state_path.name),
        dispatch_sha256=[run.digest(path) for path in attempts],
        remaining_optimization_wall_s=remaining,
        reason="Native time limit preceded the registered cumulative wall-clock limit. "
               "Resume the verified incumbent and global bound on the original worker."))
    state["status"] = "ready"
    run.write(state_path, state)
    print(f"Reopened {folder.name} with {remaining:.6f} seconds of its existing allowance.", flush=True)


def progress(root):
    """Estimate finish time even when native presolve delays the Python heartbeat."""
    started = time.time()
    methods = ("no_spbs", "scip")
    while True:
        now = time.time()
        controller = run.read(root / "status.json")
        cells = {}
        for method in methods:
            name = f"E6__s2__{method}"
            folder = root / "cells" / name
            primary = folder / "primary"
            state = run.read(primary / "primary_state.json")
            clock = run.read(primary / "solver_clock.json")
            left = max(0., state["identity"]["budget_s"] - max(clock["used_s"], state["used_s"]))
            phase = state["status"]
            overhead = 0.
            if (folder / "result.json").is_file():
                left, phase = 0., "complete"
            elif name in controller["failed_cells"]:
                phase = "failed"
            else:
                attempt = primary / f"attempt_{state['attempt']:04d}"
                # NTFS directory creation marks entry into the model build. Model
                # receipt creation immediately precedes the optimize call.
                build_times = [p.stat().st_mtime - p.parent.stat().st_ctime
                               for p in primary.glob("attempt_*/model.json")]
                build = statistics.median(build_times)
                if phase == "building":
                    overhead = max(0., build - (now - attempt.stat().st_ctime))
                elif phase == "solving" and (attempt / "model.json").is_file():
                    previous = sum(run.read(p)["optimization_wall_s"]
                                   for p in primary.glob("attempt_*/dispatch.json") if p.parent != attempt)
                    elapsed = max(0., now - (attempt / "model.json").stat().st_mtime)
                    left = min(left, max(0., state["identity"]["budget_s"] - previous - elapsed))
                elif phase not in ("time_limit","gap_met"):
                    overhead = build
                    phase = "queued"
                # Previous E6 workers spent seconds flushing native statistics,
                # freeing the model and validating schedules after optimize().
                overhead += 15.
            cells[name] = dict(phase=phase, estimated_solver_remaining_s=round(left,1),
                               estimated_model_and_finalization_s=round(overhead,1))
        eta = sum(v["estimated_solver_remaining_s"] + v["estimated_model_and_finalization_s"]
                  for v in cells.values())
        complete = sum(v["phase"] == "complete" for v in cells.values())
        failed = sum(v["phase"] == "failed" for v in cells.values())
        # The no-SPBS third attempt is the first model build of this recovery.
        first = root / "cells/E6__s2__no_spbs/primary/attempt_0003"
        elapsed = now - min(started, first.stat().st_ctime) if first.exists() else now-started
        receipt = dict(completed=complete, failed=failed, total=2, elapsed_s=round(elapsed,1),
                       estimated_remaining_wall_s=round(eta,1), estimated_total_wall_s=round(elapsed+eta,1),
                       updated_epoch_s=now, cells=cells, concurrency=1,
                       estimate_basis="Serial E6 search. Remaining cumulative optimization allowance, "
                                      "elapsed time since the model receipt during native presolve, "
                                      "same-cell historical model builds and 15 s finalization per cell. "
                                      "The extrapolation is used for ETA only.")
        run.write(root / "recovery_e6_status.json", receipt)
        print(f"Recovered {complete}/2 | failed {failed} | elapsed {run.clock_text(elapsed)} | "
              f"total ~{run.clock_text(elapsed+eta)} | remaining ~{run.clock_text(eta)} | "
              + ", ".join(f"{k}: {v['phase']}" for k,v in cells.items()), flush=True)
        if complete + failed == 2 or controller["state"] == "failed":
            return
        time.sleep(10)


def verify_recovery(root):
    """Reconcile each credited second and selector call with native attempt receipts."""
    import publication
    import stages

    protocol = run.read(root / "protocol.json")
    cfg, lower = stages.case_config("E6")
    reference = publication.verify_one(root / "cells/E6__s2__full", ("E6",2,"full"),
                                       protocol, None, cfg, lower, stages)
    audit = {}
    for method in ("no_spbs", "scip"):
        key = ("E6", 2, method)
        name = run.cell_id(*key)
        folder = root / "cells" / name
        row = publication.verify_one(folder, key, protocol, reference, cfg, lower, stages)
        primary = folder / "primary"
        state = run.read(primary / "primary_state.json")
        cap = state["identity"]["budget_s"]
        used = 0.
        calls = 0
        attempts = []
        for number in range(1, state["attempt"]+1):
            path = primary / f"attempt_{number:04d}"
            receipt = run.read(path / "dispatch.json")
            if (run.digest(path / "cut_decisions.csv") != receipt["cut_decisions_sha256"] or
                    run.digest(path / "native_statistics.json") != receipt["native_statistics_sha256"] or
                    run.digest(path / "model.json") != run.digest(primary / "attempt_0001/model.json")):
                raise ValueError(f"Native receipts or model identity differ in {path}")
            plugins = run.read(path / "native_statistics.json").get("cutsel", {}).get("plugins", {})
            if receipt["plugins"] != plugins:
                raise ValueError(f"Native selector statistics differ in {path}")
            if method == "scip":
                count = sum(p["calls"] for p in plugins.values())
            else:
                count = receipt["direct"]["calls"]
                if count != plugins.get("manuscript_cutsel", {}).get("calls",0):
                    raise ValueError(f"Policy and selector counts differ in {path}")
            credited = min(max(0., cap-used), receipt["optimization_wall_s"])
            attempts.append(dict(attempt=number, native_status=receipt["native_status"],
                                 optimize_wall_s=receipt["optimization_wall_s"], credited_wall_s=credited,
                                 selector_calls=count, dispatch_sha256=run.digest(path / "dispatch.json")))
            used += credited
            calls += count
        if not math.isclose(used, row["stage_A_s"], abs_tol=1e-6, rel_tol=0) or calls != row["actual_cut_calls"]:
            raise ValueError(f"Attempt-level time or calls do not reconcile for {name}")
        audit[name] = dict(attempts=attempts, verified_endpoint=row, model_sha256=run.digest(
            primary / "attempt_0001/model.json"), physical_checks=run.read(folder / "result.json")["replay"]["physical_checks"])
    run.immutable(root / "recovery_e6_validation.json", audit)
    return audit


if __name__ == "__main__":
    root = run.PAPER / "results" / run.HERE.name
    if sys.argv[1:] == ["--progress"]:
        progress(root)
        raise SystemExit()
    if sys.argv[1:] == ["--verify"]:
        for name, data in verify_recovery(root).items():
            print(name, data["verified_endpoint"], flush=True)
        raise SystemExit()
    pending = {("E6",2,arm):root / "cells" / run.cell_id("E6",2,arm) for arm in ("no_spbs","scip")}
    with run.controller_lock(root / "controller.lock"):
        running, _ = run.active_processes(pending)
        for key, folder in pending.items():
            if key not in running:
                with run.controller_lock(folder / "worker.lock"):
                    reopen_native_timeout(folder)
                    restore_progress(folder)
        args = SimpleNamespace(cases=("D6","E6"), seeds=(1,2,3), methods=run.METHODS,
                               full_cap=3600., jobs=3, large_jobs=1, min_free_gb=3.,
                               max_attempts=2, poll=3., report_interval=15.)
        raise SystemExit(run.monitor(args, root))
