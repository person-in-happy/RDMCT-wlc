"""Replay each selected Table 4 schedule in the original unlimited-candidate equipment model."""
import argparse
from functools import lru_cache
import gzip
import hashlib
import json
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path[:0] = [str(HERE.parent / "stall_nodes_20261127"), str(HERE.parent / "lex_campaign_20261127")]
from phases import (CHECK_TOL, Config, Integrated, checked_assignment, check_start_matches,
                    constrain_seed, normalize_schedule, process_auxiliaries, release_fixed, values_of, verify_events)
from grippers import HANDS
from inputs import case_spec
from publish import CASES, METHODS, SEEDS, BUDGET, check_point, json_bytes, read, sha, write


@lru_cache(maxsize=1)
def audit_signature():
    backend = JMS / "model4_pjob_nonprocessing_20261103"
    sources = [Path(__file__).resolve(), HERE / "publish.py",
               HERE.parent / "lex_campaign_20261127/campaign_audit.py",
               HERE.parent / "terminal_unload_20261125/extended_model.py",
               HERE.parent / "terminal_unload_20261125/replay_events.py",
               HERE.parent / "square_residence_20261125/score.py",
               HERE.parent / "stall_nodes_20261127/phases.py"]
    sources.extend(backend / (s + ".py") for s in
                   ("model", "seed", "physical_seed", "joint_pairing_model", "joint_chamber_cycle_model",
                    "pjobs", "pjob_order", "grippers", "validate", "physical_validate"))
    import pyscipopt
    return dict(sources={p.relative_to(JMS).as_posix(): sha(p) for p in sources},
                pyscipopt=pyscipopt.__version__, feastol=1e-7, event_tolerance=CHECK_TOL)


class NativeSession:
    """A single original model per physical case, with all temporary fixes released after each replay."""
    def __init__(self, config):
        self.cfg = Config(**config)
        if self.cfg.max_pairs or self.cfg.max_cycles:
            raise ValueError("Original model requires its full safe candidate counts")
        self.x = None

    def model(self):
        if self.x is None:
            self.x = Integrated(self.cfg)
            x = self.x
            m = x.model
            m.hideOutput()
            m.setIntParam("parallel/maxnthreads", 1)
            m.setIntParam("lp/threads", 1)
            m.setIntParam("timing/clocktype", 2)
            m.setIntParam("limits/solutions", 1)
            m.setRealParam("limits/time", 90.)
            m.setRealParam("numerics/feastol", audit_signature()["feastol"])
            self.score_objective = x.minimize_process_score()
        return self.x

    def close(self):
        if self.x is not None:
            self.x.model.freeProb()
            self.x = None

    def validate(self, canon, expected):
        x = self.model()
        m = x.model
        physical, score = verify_events(canon)
        fixed = constrain_seed(x, canon, times=True)
        for job in canon["jobs"]:
            if self.cfg.vtr_hand_policy == "clean_dirty":
                for leg in ("in", "out"):
                    hand = HANDS.index(job["vtr_hand_" + leg])
                    v = x.vtr_hands[job["name"] + "_" + leg, hand]
                    fixed.append((v, v.getLbOriginal(), v.getUbOriginal()))
                    m.chgVarLb(v, 1)
                    m.chgVarUb(v, 1)
        # Explicitly select each final orientation even at zero-valued inactive event times.
        priority = {(e["chamber"], e["cycle"]) for e in canon["events"]
                    if e["name"].startswith("rot_priority_")}
        for slot, v in x.product_first.items():
            fixed.append((v, v.getLbOriginal(), v.getUbOriginal()))
            m.chgVarLb(v, int(slot in priority))
            m.chgVarUb(v, int(slot in priority))
        try:
            m.optimize()
            status = str(m.getStatus())
            if status == "userinterrupt":
                raise KeyboardInterrupt
            sol = m.getBestSol()
            if sol is None:
                raise ValueError(f"Fixed-event replay ended with {status} and no native witness")
            values = values_of(x, sol)
        finally:
            m.freeTransform()
            release_fixed(m, fixed)
        values.update(process_auxiliaries(x, canon, score))
        values[x.cmax.name] = score["cmax"]
        sol = checked_assignment(x, values)
        try:
            decoded, measured = check_start_matches(x, sol, canon)
            by_event = {e["name"]: e for e in decoded["events"]}
            largest = max(abs(e[tag] - by_event[e["name"]][tag]) for e in canon["events"]
                          for tag in ("start", "end"))
            expected_hands = {w["name"]: tuple(w.get("vtr_hand_" + s) for s in ("in", "out"))
                              for w in canon["jobs"]}
            if any(expected_hands[w["name"]] != tuple(w.get("vtr_hand_" + s) for s in ("in", "out"))
                   for w in decoded["jobs"]):
                raise ValueError("Native assignment changes reported hand identities")
            cycles = {(c["chamber"], c["index"]): c for c in decoded["cycles"]}
            if len(cycles) != len(canon["cycles"]):
                raise ValueError("Native assignment changes occupied cycles")
            for c in canon["cycles"]:
                got = cycles[c["chamber"], c["index"]]
                if (set(c["pairs"]) != set(got["pairs"])
                        or any(c[t] != got[t] for t in ("mode", "front", "counter"))
                        or any(abs(c[t]-got[t]) > CHECK_TOL for t in ("start", "end"))):
                    raise ValueError("Native assignment changes a chamber cycle")
            native = dict(cmax=m.getSolVal(sol, x.cmax), secondary=m.getSolObjVal(sol))
            for k, value in native.items():
                if max(abs(value - measured[k]), abs(value - expected[k])) > CHECK_TOL:
                    raise ValueError(f"Native and independent physical objectives differ for {k}")
        finally:
            m.freeSol(sol)
        sparse = {k: v for k, v in values.items() if v}
        return sparse, dict(valid=True, fixed_event_native_status=status, native_objectives=native,
                            physical_checks=physical["checks"], max_event_time_discrepancy=largest,
                            priority_turns=len(priority), candidate_pairs=x.P, cycles_per_chamber=x.Q,
                            full_original_domain=not x.bounded, variables=m.getNVars(transformed=False),
                            checked_original_rows=m.getNConss(transformed=False))


def verify_cell(output, case, method, seed, schedule_path, metrics, *, spec=None, session=None):
    """Return a verified row or raise with the reason. Complete assignments are persisted by physical hash."""
    spec = spec or case_spec(case)
    output = Path(output).resolve()
    path = Path(schedule_path).resolve()
    raw = read(path)
    physical = check_point(raw, metrics, spec)
    machine = session or NativeSession(spec["config"])
    canon = normalize_schedule(machine.cfg, raw)
    canon["cmax"] = physical["cmax"]
    fields = ("config", "jobs", "pairs", "events", "cycles", "cmax")
    canonical = {k: canon[k] for k in fields}
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                                       allow_nan=False).encode("utf8")).hexdigest()
    cache = output / "native_validation" / digest
    record = cache / "record.json"
    sig = audit_signature()
    assignment = cache / "assignment.json.gz"
    try:
        existing = read(record) if record.is_file() else None
        if existing and existing["audit_signature"] == sig:
            if (not existing["valid"] or existing["physical_schedule_sha256"] != digest
                    or sha(assignment) != existing["assignment_sha256"]):
                raise ValueError(f"Native audit cache integrity failure at {cache}")
            detail = existing
        else:
            start = time.monotonic()
            sparse, detail = machine.validate(canon, physical)
            if not detail["full_original_domain"]:
                raise ValueError("Audit model unexpectedly restricted the candidate domain")
            write(assignment, gzip.compress(json_bytes(sparse), mtime=0))
            detail.update(assignment_sha256=sha(assignment), physical_schedule_sha256=digest,
                          audit_signature=sig, verification_seconds=time.monotonic()-start)
            write(record, json_bytes(detail))
    finally:
        if session is None:
            machine.close()
    return dict(case=case, method=method, seed=seed, valid=True,
                record=record.relative_to(output).as_posix(), source_schedule_sha256=sha(path),
                physical_schedule_sha256=digest, native_objectives=detail["native_objectives"],
                checked_original_rows=detail["checked_original_rows"])


def run(output, *, progress=False):
    output = Path(output).resolve()
    rows, failed, pending = [], [], []
    target = output / "native_audit.json"
    begin = time.monotonic()
    available = {f"{k}__{m}__s{s}": CASES[k][0] for k in CASES for m in METHODS for s in SEEDS
                 if (output / "cells" / f"{k}__{m}__s{s}" / "result.json").is_file()}
    sample = {size: [] for size in (2, 4, 8, 16)}
    initial_seconds = {2: .5, 4: 1.5, 8: 4., 16: 17.}
    for key in CASES:
        spec = case_spec(key)
        session = NativeSession(spec["config"])
        try:
            for method in METHODS:
                for seed in SEEDS:
                    name = f"{key}__{method}__s{seed}"
                    folder = output / "cells" / name
                    if not (folder / "result.json").exists():
                        pending.append(name)
                        continue
                    started = time.monotonic()
                    try:
                        result = read(folder / "result.json")
                        if (result["case"], result["method"], result["seed"], result["budget_seconds"],
                                result["input_sha256"]) != (key, method, seed, BUDGET, spec["input_sha256"]):
                            raise ValueError("Source cell identity mismatch")
                        endpoint = (folder / result["endpoint"]).resolve()
                        if (not endpoint.is_relative_to((folder / "artifacts").resolve())
                                or sha(endpoint) != result["endpoint_sha256"]):
                            raise ValueError("Source endpoint hash/path mismatch")
                        meta = read(endpoint)
                        path = endpoint.parent / "schedule.json.gz"
                        if (sha(path) != meta["hashes"][path.name] or meta["record"]["valid"] is not True
                                or meta["record"]["method"] != method):
                            raise ValueError("Source schedule hash or recorded method/validity mismatch")
                        rows.append(verify_cell(output, key, method, seed, path, meta["record"]["metrics"],
                                                spec=spec, session=session))
                    except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, AssertionError) as exc:
                        session.close()
                        failed.append(dict(cell=name, error_type=type(exc).__name__, error=str(exc)))
                    elapsed = time.monotonic()-begin
                    size = CASES[key][0]
                    available.pop(name, None)
                    sample[size].append(time.monotonic()-started)
                    rates = {n: sum(sample[n])/len(sample[n]) if sample[n] else initial_seconds[n]
                             for n in initial_seconds}
                    remaining = sum(rates[n] for n in available.values())
                    write(output / "native_audit_progress.json", json_bytes(dict(
                        completed=len(rows), failed=len(failed), pending_existing_inputs=len(available),
                        elapsed_seconds=elapsed, estimated_remaining_seconds=remaining,
                        estimated_total_seconds=elapsed+remaining, last_cell=name, rates_by_wafer_count=rates,
                        estimate_basis="Mean measured seconds per endpoint at the same size, including cache hits; "
                                       "startup uses 0.5/1.5/4/17 seconds from isolated same-model replay. "
                                       "ETA covers endpoints available at audit launch.")))
                    if progress:
                        print(f"Native event audit: {len(rows)} validated, {len(failed)} failed; {name}; "
                              f"elapsed {elapsed:.1f}s, estimated remaining {remaining:.1f}s", flush=True)
        finally:
            session.close()
    total = len(CASES)*len(METHODS)*len(SEEDS)
    result = dict(expected=total, verified=len(rows), complete=len(rows) == total and not failed,
                  failed=failed, pending=pending, rows=rows, numerical_tolerance=CHECK_TOL)
    write(target, json_bytes(result))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=JMS / "results" / HERE.name)
    parser.add_argument("--require-complete", action="store_true")
    args = parser.parse_args()
    result = run(args.output, progress=True)
    print(f"Original-model audit {result['verified']}/{result['expected']}, failures {len(result['failed'])}")
    if result["failed"] or (args.require_complete and not result["complete"]):
        raise SystemExit(1)
