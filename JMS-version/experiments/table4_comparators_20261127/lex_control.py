"""Matched sequential SCIP and staged RL-DMCT runs on the same physical model."""
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lex_campaign_20261127"))
import solver as lex
from single_objective import run_native_primary


PHASES = {"lex_scip": ("A", "B3"), "rl_lex": ("A", "B1", "B2", "B3")}


def _default_primary(schedule, assignment, spec, deadline, checkpoint):
    archive = lex.Archive("A", schedule, assignment, spec, checkpoint)
    archive.publish("validated_input")
    try:
        if (spec["spbs_seconds"] > 0 and lex._remaining(deadline)
                and not archive.record("checking")["certified_global"]):
            lex._spbs(archive, deadline)
        if lex._remaining(deadline) and not archive.record("checking")["certified_global"]:
            run_native_primary(archive, deadline, default_scip=True)
    except MemoryError:
        archive.status = "memlimit"
    except ValueError as exc:
        if "Cannot lift the starting events" not in str(exc) or lex._remaining(deadline) > .1:
            raise
        archive.status = "timelimit_during_lift"
    if archive.record("checking")["certified_global"]:
        reason = "global_bound_met"
    else:
        reason = "timelimit" if archive.status == "not_started" else archive.status
    return archive.publish(reason)


def _summary(rec, elapsed):
    fields = ("stage", "stop_reason", "certified_global", "global_lower", "lower", "upper",
              "metrics", "scope", "native_status", "policy_calls", "nodes", "spbs_wall_seconds")
    return {k: rec[k] for k in fields} | {"elapsed_seconds": elapsed}


def run(method, schedule, assignment, spec, deadline, checkpoint=None):
    """Use an absolute monotonic endpoint. A resumed cell supplies its latest checkpoint and elapsed_seconds."""
    phases = PHASES[method]
    begin = time.monotonic()
    prior_elapsed = float(spec.get("elapsed_seconds", 0.))
    elapsed = lambda: prior_elapsed + time.monotonic() - begin
    total = float(spec.get("budget_seconds", 240.))
    latest = float(spec.get("handoff_seconds", 180.))
    if latest <= 0 or total <= latest or prior_elapsed < 0:
        raise ValueError("Expected a positive primary allowance and a larger total budget")
    previous = spec.get("resume_record") or {}
    start_metrics = lex.verify_events(schedule)[1]
    if previous:
        if previous["method"] != method or previous["metrics"] != start_metrics:
            raise ValueError("Lexicographic checkpoint and supplied physical schedule differ")
        state = dict(previous["lex_state"])
        state["finished"] = dict(state["finished"])
        if previous.get("cell_finished"):
            return previous, schedule, assignment
    else:
        state = dict(finished={}, active="A", phase_start=0., initial=start_metrics,
                     primary_cap=None, B_budget=None, lb_A=spec["lb_A"], lb_B=spec["lb_B"])
    best = [schedule, assignment]
    final = None

    def capture(rec, sched, values, *, cell_finished=False):
        nonlocal final
        key = "lb_A" if rec["stage"] == "A" else "lb_B"
        state[key] = max(float(state[key]), rec["global_lower"])
        score = rec["metrics"]
        full_proof = (abs(score["cmax"] - state["lb_A"]) <= lex.EPS
                      and abs(score["secondary"] - state["lb_B"]) <= lex.EPS)
        final = dict(rec, method=method, initial_metrics=state["initial"],
                     phase_certified_global=rec["certified_global"], certified_global=full_proof,
                     global_lower_A=state["lb_A"], global_lower_B=state["lb_B"],
                     objective="lexicographic(f_A,f_B)", cell_finished=cell_finished,
                     lex_state=dict(state, finished=dict(state["finished"])))
        best[:] = [sched, values]
        if checkpoint is not None:
            checkpoint(final, sched, values)

    for stage in phases:
        if stage in state["finished"]:
            continue
        if state["active"] != stage:
            raise ValueError("Noncontiguous lexicographic stage checkpoint")
        phase_start = state["phase_start"]
        phase_end = latest if stage == "A" else total
        if stage in ("B1", "B2"):
            fraction = .10 if stage == "B1" else .60
            phase_end = min(total, phase_start + fraction * state["B_budget"])
        # Use the declared programme cutoff even after an interrupted worker is resumed.
        absolute_end = min(deadline, begin + phase_end - prior_elapsed)
        available = lex._remaining(absolute_end)
        # The controller handles final file I/O. Each native search separately
        # needs headroom for original-row checks, model cleanup and the handoff.
        reserve = min(12., .05 * available)
        soft_end = absolute_end - reserve
        local_spec = dict(spec, lb_A=state["lb_A"], lb_B=state["lb_B"])
        if stage == "A":
            # Restart the native tree with the validated incumbent; never start
            # another 60-second initialisation after an interrupted stage.
            local_spec["spbs_seconds"] = 0. if previous else float(spec.get("spbs_seconds", 60.))
        else:
            local_spec["primary_cap"] = state["primary_cap"]
        last_on_time = [None]

        def publish_stage(rec, sched, values):
            if time.monotonic() <= absolute_end:
                last_on_time[0] = rec, sched, values
                capture(rec, sched, values)

        if method == "lex_scip" and stage == "A":
            endpoint = _default_primary(*best, local_spec, soft_end, publish_stage)
        else:
            endpoint = lex.solve_stage(stage, *best, local_spec, soft_end, publish_stage)
        if time.monotonic() > absolute_end:
            # Checkpoint only candidates already audited inside the allowance.
            # Even if a model build or native cleanup runs late the incumbent is retained.
            if last_on_time[0] is None:
                seed = lex.Archive(stage, *best, local_spec, None)
                endpoint = seed.publish("wall_limit")
            else:
                rec, sched, values = last_on_time[0]
                endpoint = dict(rec, stop_reason="wall_limit"), sched, values
        rec, sched, values = endpoint
        stage_spent = max(0., elapsed() - phase_start)
        state["finished"][stage] = _summary(rec, stage_spent)
        if stage == "A":
            state["primary_cap"] = rec["metrics"]["cmax"]
            state["B_budget"] = max(0., total - elapsed())
        phase_proven = stage != "A" and rec["certified_global"]
        ended = phase_proven or stage == phases[-1] or time.monotonic() >= deadline
        state["active"] = None if ended else phases[phases.index(stage) + 1]
        state["phase_start"] = elapsed()
        capture(rec, sched, values, cell_finished=ended)
        if ended:
            break
    return final, *best
