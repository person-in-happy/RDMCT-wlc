"""Project the matched campaign's registration-cap scenario from read-only snapshots."""
import argparse
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import time

JMS = Path(__file__).resolve().parents[2]
OUT = JMS / "results/target_matched_20261127"
ORIGINAL = JMS / "results/lex_campaign_20261127"
HEAVY_SLOTS = 2  # The matched controller's joint cap for new 16-wafer references and comparators.


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}


def stamp(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


@dataclass(frozen=True)
class Job:
    name: str
    case: str
    pool: str
    seconds: float
    started: bool = False
    dependency: str = ""
    exclusive: bool = False

    @property
    def heavy(self):
        return self.case.startswith("n16_")


def fits(job, current, total, references, original, original_heavy):
    if job.pool == "observe":
        return True
    if job.pool == "original":
        peers = [other for other in current if other.pool == "original"]
        return (len(peers) < original and
                not (peers and (job.exclusive or any(p.exclusive for p in peers))) and
                (not job.heavy or sum(p.heavy for p in peers) < original_heavy))
    peers = [other for other in current if other.pool in ("reference", "compare")]
    return (len(peers) < total and (not job.heavy or sum(p.heavy for p in peers) < HEAVY_SLOTS)
            and (job.pool != "reference" or sum(p.pool == "reference" for p in peers) < references))


def simulate(jobs, slots):
    current = {job: job.seconds for job in jobs if job.started}
    waiting = [job for job in jobs if not job.started]
    finished = {}
    clock = 0.
    while current or waiting:
        for job, end in list(current.items()):
            if end <= clock:
                finished[job.name] = end
                del current[job]
        for job in waiting.copy():
            if job.dependency and job.dependency not in finished:
                continue
            if fits(job, current, **slots):
                current[job] = clock + job.seconds
                waiting.remove(job)
        if current:
            clock = min(current.values())
        elif waiting:
            raise ValueError("Unresolved reference or unavailable resource slots")
    return finished


def charged(state, field, now):
    elapsed = state.get(field, 0.)
    a = state.get("active")
    if a:
        elapsed += max(0., min(now, a["deadline"]) - a["started"])
    return elapsed


def forecast(out, source, now):
    manifest, original = read(out / "manifest.json"), read(source / "manifest.json")
    status = read(out / "status.json")
    if not manifest or not original or not status:
        raise FileNotFoundError("Waiting for the matched and original manifests and campaign status")
    cells = read(out/"table4_scope.json").get("cells",manifest["cells"])
    keys = status.get("active_cases", original["keys"])
    cells = [cell for cell in cells if cell[0] in keys]
    slots = dict(total=manifest["comparator_lanes"], references=manifest["max_new_references"],
                 original=original["jobs"], original_heavy=original["resources"]["simultaneous_16_max"])
    jobs, releases, budgets, failures = [], {}, {}, []
    local_references = set(status["active_new_references"])
    for key in keys:
        cap = original["budgets_A_total_seconds"][key][1]
        for seed in manifest["seeds"]:
            name = f"{key}__s{seed}"
            registered = read(out / "targets" / (name + ".json"))
            budgets[name] = registered["T_R"] if registered else cap
            if registered:
                continue
            statefile = (source if seed == 1 else out / "references" / name) / key / "case.json"
            st = read(statefile)
            if st.get("state") == "failed":
                failures.append(name)
            left = 0. if st.get("state") == "completed" else max(0., cap - charged(st, "elapsed_seconds", now))
            jobs.append(Job(name, key, "original" if seed == 1 else "reference", left,
                            bool(st.get("active")) or name in local_references,
                            exclusive=st.get("exclusive_after_memory_pause", False)))
            releases[name] = name
    # Preserve the controller's reservation order for new references, then use
    # its registered comparator order. The original seed-1 pool is independent.
    completed = 0
    observed = {}
    for key, method, seed in cells:
        name, ref = f"{key}__{method}__s{seed}", f"{key}__s{seed}"
        root = out / "cells" / name
        result = read(root / "result.json")
        if result:
            completed += 1
            obs = observed.setdefault(key + "__" + method, {"runs": 0, "hits": 0, "hit_seconds": []})
            obs["runs"] += 1
            if result["target_hit"]:
                obs["hits"] += 1
                obs["hit_seconds"].append(result["hit_time_seconds"])
            continue
        st = read(root / "state.json")
        if st.get("status") == "failed":
            failures.append(name)
        if st.get("status") == "observing":
            left = st["until"] - now if st.get("until") is not None else st["observation_left"]
            jobs.append(Job(name, key, "observe", max(0., left), True))
        else:
            left = max(0., budgets[ref] - charged(st, "spent", now))
            jobs.append(Job(name, key, "compare", left, bool(st.get("active")), releases.get(ref, "")))
    ends = simulate(jobs, slots)
    heavy = [j for j in jobs if j.heavy and j.pool in ("compare", "reference")]
    mode = status["mode"]
    reported_at = datetime.fromisoformat(status["updated"]).timestamp()
    elapsed = status["elapsed_seconds"] + (max(0., now - reported_at) if mode == "running" else 0.)
    remaining = max(ends.values(), default=0.)
    reliable = mode == "running" and not failures and now - reported_at < 90
    return dict(mode=mode, cases=list(keys), updated=stamp(now), controller_updated=status["updated"], completed=completed,
                expected=len(cells), references_ready=len(budgets)-len(releases),
                reference_count=len(budgets), elapsed_seconds=elapsed, scenario_remaining_seconds=remaining,
                scenario_total_seconds=elapsed+remaining,
                projected_finish=(stamp(now + remaining) if reliable else (status["updated"] if mode == "finished" else None)),
                new_concurrency=slots["total"], new_reference_concurrency=slots["references"],
                new_16_concurrency=HEAVY_SLOTS, original_concurrency=slots["original"],
                original_16_concurrency=slots["original_heavy"], active=[j.name for j in jobs if j.started],
                remaining_new_16_jobs=len(heavy), remaining_new_16_references=sum(j.pool == "reference" for j in heavy),
                remaining_new_16_worker_seconds=sum(j.seconds for j in heavy),
                new_16_capacity_lower_bound_seconds=sum(j.seconds for j in heavy)/HEAVY_SLOTS,
                simulated_original_reference_release_seconds={j.name: ends[j.name] for j in jobs if j.pool=="original"},
                failed=failures, same_case_method_observations=observed,
                basis="Full paired-budget scenario. Released references use their actual T_R. Unreleased ones use "
                      "their registered cap. Subtract cumulative charged time per worker. No future early hit or "
                      "proof assumed. Require matching reference completion before dispatch. Honor original and new "
                      "slot limits, active jobs, observation windows and the controller's order. Assume available "
                      "memory permits admission, uninterrupted service and negligible dispatch, validation and "
                      "publication delays. The 16-wafer lower bound applies to this scenario only. Observed hit "
                      "times are descriptive by case and method; targets and budgets can vary across seeds.")


def save(path, value):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(.06)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUT, help="matched campaign directory")
    parser.add_argument("--original", type=Path, default=ORIGINAL, help="read-only seed-1 campaign")
    parser.add_argument("--follow", action="store_true")
    parser.add_argument("--interval", type=float, default=45.)
    parser.add_argument("--json", action="store_true", help="print JSON instead of a status line")
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval must be positive")
    while True:
        try:
            now = time.time()
            current = forecast(args.output, args.original, now)
            warm = read(args.output.parent / "table4_warm16_20261128" / "status.json")
            if current["expected"] == 36 and warm:
                left = max(current["scenario_remaining_seconds"], warm["estimated_remaining_seconds"])
                warm_stamp = datetime.fromisoformat(warm["updated"]).timestamp()
                modes = {current["mode"], warm["mode"]}
                running = modes <= {"finished", "running"} and not warm["failures"] and not current["failed"]
                fresh = ((warm["mode"] == "finished" or now-warm_stamp < 90)
                         and (current["mode"] == "finished" or current["projected_finish"] is not None))
                current["whole_table"] = dict(
                    completed=current["completed"]+warm["completed"], expected=60,
                    references_ready=current["references_ready"]+warm["refs_ready"], references_expected=15,
                    small_remaining_hours=current["scenario_remaining_seconds"]/3600,
                    warm16_remaining_hours=warm["estimated_remaining_seconds"]/3600,
                    remaining_hours=left/3600, projected_finish=stamp(now+left) if running and fresh else None,
                    warm16_mode=warm["mode"], all_terminal="running" not in modes and "pausing" not in modes,
                    basis="Parallel cohorts, remaining paired allowances and local slot limits. "
                          "Additional memory waits and future early stops can change the forecast.")
            save(args.output / "eta.json", current)
        except (OSError, json.JSONDecodeError) as exc:
            if not args.follow:
                raise
            print(f"Waiting for readable campaign snapshots: {exc}", flush=True)
        else:
            if args.json:
                print(json.dumps(current, ensure_ascii=False), flush=True)
            else:
                print(f"{current['updated']}  {current['mode']}  verified targets {current['references_ready']}/"
                      f"{current['reference_count']}  controls {current['completed']}/{current['expected']}  "
                      f"failed {len(current['failed'])}  elapsed {current['elapsed_seconds']/3600:.2f}h  "
                      f"full-cap scenario remaining {current['scenario_remaining_seconds']/3600:.2f}h, "
                      f"total {current['scenario_total_seconds']/3600:.2f}h, finish {current['projected_finish']}  "
                      f"cases {', '.join(current['cases'])}", flush=True)
            whole = current.get("whole_table")
            if whole and not args.json:
                print(f"Whole Table 4: {whole['completed']}/60 controls, {whole['references_ready']}/15 references; "
                      f"remaining full-budget scenario {whole['remaining_hours']:.2f}h, "
                      f"finish {whole['projected_finish']}", flush=True)
            stop = whole["all_terminal"] if whole else current["mode"] in ("finished","failed","paused")
            if not args.follow or stop:
                return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
