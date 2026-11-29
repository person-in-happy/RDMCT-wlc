"""Stop on the first validated product-return target, irrespective of the process score."""
import hashlib
import importlib.util
import math
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
LEGACY = HERE.parent / "table4_comparators_20261127"
LEX = HERE.parent / "lex_campaign_20261127"
sys.path[:0] = [str(LEGACY), str(LEX)]
from campaign_audit import audit_schedule, read

EPS = 1e-6 + 1e-9


class TargetFound(Exception):
    """Used to leave Python-level NSGA-II decoding at the scoring call."""


def elapsed_record(rec, method, metrics, source):
    return dict(rec, valid=True, method=method, metrics=metrics,
                stage="target_hit", stop_reason=source, cell_finished=True)


class Monitor:
    def __init__(self, method, spec, deadline, checkpoint=None):
        self.began = time.monotonic()
        self.spec = spec
        self.method = method
        self.limit = float(spec["reference"]["T_R"])
        self.target = float(spec["reference"]["fA_R"])
        self.prior = float(spec["elapsed_seconds"])
        if not (math.isfinite(self.limit) and self.limit > 0 and math.isfinite(self.target)
                and math.isfinite(self.prior) and self.prior >= 0):
            raise ValueError("Invalid wall-clock reference, target, or accumulated time")
        self.deadline = min(deadline, self.began + max(0., self.limit - self.prior))
        self.checkpoint = checkpoint
        self.hit = None
        self.session = None
        self.observations = dict((spec.get("resume_record") or {}).get("monitor_counts") or {})
        for k in ("candidate_checks", "target_checks", "native_rejections", "late_certificates"):
            self.observations.setdefault(k, 0)
        self.last_rejection = None
        self.latest = None
        self.initial = None
        self.initial_certificate = None

    def elapsed(self):
        return self.prior + time.monotonic() - self.began

    def possible(self, cmax, secondary=None):
        return math.isfinite(cmax) and cmax <= self.target + EPS

    def physical(self, schedule):
        measured = audit_schedule(schedule, self.spec["key"])
        measured["square_penalty"] = measured["residence_range"]**2/2
        return measured

    def registered_initial(self, schedule):
        path = JMS / self.spec["start_schedule"]
        certificate = self.spec.get("initial_certificate")
        if not certificate:
            return None
        if (certificate["certified"] is not True or certificate["input_sha256"] != self.spec["input_sha256"]
                or hashlib.sha256(path.read_bytes()).hexdigest() != certificate["input_sha256"]
                or certificate["original_rows"] <= 0 or certificate["physical_checks"] <= 0):
            raise ValueError("Shared initial row certificate does not match the registered input")
        src = HERE.parent / "terminal_unload_20261125/extended_model.py"
        extended_digest = certificate.get("extended_model_sha256", certificate.get("model_sha256"))
        if extended_digest != hashlib.sha256(src.read_bytes()).hexdigest():
            raise ValueError("Shared initial row certificate uses a different equipment model")
        if schedule != read(path):
            return None
        self.initial = schedule
        self.initial_certificate = dict(valid=True, checked_original_rows=certificate["original_rows"],
                                        shared_input_certificate=certificate)
        return self.initial_certificate

    def independent_rows(self, schedule, physical):
        if self.initial_certificate and schedule is self.initial:
            return self.initial_certificate
        from native_audit import NativeSession
        from phases import normalize_schedule
        if self.session is None:
            self.session = NativeSession(self.spec["config"])
        x = self.session.model()
        remaining = self.deadline-time.monotonic()
        if remaining <= .001:
            return None
        x.model.setRealParam("limits/time", min(90., remaining))
        canon = normalize_schedule(self.session.cfg, schedule)
        canon["cmax"] = physical["cmax"]
        _, rows = self.session.validate(canon, physical)
        return rows

    def verification(self, schedule, measured, validator=None):
        try:
            rows = validator() if validator else self.independent_rows(schedule, measured)
        except ValueError as exc:
            # A physically plausible output can violate hidden original resource rows.
            self.last_rejection = str(exc)
            self.observations["native_rejections"] += 1
            return None
        if not rows:
            return None
        if rows.get("valid") is not True or rows.get("checked_original_rows", 0) <= 0:
            raise ValueError(f"Missing original-row attestation: {rows}")
        return rows

    def fields(self):
        return dict(target_hit=self.hit is not None, hit_time_seconds=None if self.hit is None else
                    self.hit["hit_time_seconds"], reference_fA=self.target, time_limit_seconds=self.limit,
                    target_tolerance=EPS, monitor_counts=dict(self.observations),
                    last_native_rejection=self.last_rejection)

    def accept_hit(self, schedule, measured, source, rows, at):
        if self.hit is not None:
            return True
        self.hit = dict(schedule=schedule, metrics=measured, source=source, native_validation=rows,
                        hit_time_seconds=at)
        result = self.hit_result()
        if self.checkpoint:
            self.checkpoint(*result)
        return True

    def consider(self, schedule, source, native_validator=None, *, physical=None):
        if self.hit is not None:
            return True
        if time.monotonic() >= self.deadline:
            return False
        self.observations["candidate_checks"] += 1
        measured = self.physical(schedule) if physical is None else physical
        if not self.possible(measured["cmax"]):
            return False
        self.observations["target_checks"] += 1
        rows = self.verification(schedule, measured, native_validator)
        if self.hit is not None:
            return True
        now = time.monotonic()
        if now > self.deadline:
            self.observations["late_certificates"] += 1
            return False
        if rows is None:
            return False
        return self.accept_hit(schedule, measured, source, rows, self.prior + now - self.began)

    def hit_result(self):
        h = self.hit
        initial = h["source"] == "shared_certified_initial"
        r = elapsed_record(self.fields(), self.method, h["metrics"], "initial_hit" if initial else "target_hit")
        r.update(hit_source=h["source"], native_validation=h["native_validation"],
                 initial_hit=initial, evaluation_seconds=h["hit_time_seconds"],
                 checkpoint_observed_wall_seconds=self.elapsed())
        return r, h["schedule"], None

    def remember(self, record, schedule, assignment):
        if self.hit or time.monotonic() > self.deadline:
            return
        retained = dict(record, **self.fields())
        retained["checkpoint_observed_wall_seconds"] = self.elapsed()
        if self.method == "nsga2" and isinstance(assignment, dict):
            for item in assignment.get("front", []):
                if item["schedule"] is schedule or item["schedule"] == schedule:
                    retained["native_validation"] = item.get("native_validation")
                    retained["best_verified_time_seconds"] = item.get("verified_time_seconds")
                    break
        elif retained.get("original_rows_checked", 0) > 0:
            retained["native_validation"] = dict(valid=True, checked_original_rows=retained["original_rows_checked"],
                                                 source="native archive checked the polished original assignment")
            retained["best_verified_time_seconds"] = self.elapsed()
        if self.latest and self.latest[1] == schedule:
            for key in ("native_validation", "best_verified_time_seconds"):
                if self.latest[0].get(key) is not None:
                    retained[key] = self.latest[0][key]
        self.latest = retained, schedule, assignment
        if self.checkpoint:
            self.checkpoint(*self.latest)

    def close(self):
        if self.session:
            self.session.close()


def nsga(method, schedule, assignment, spec, monitor):
    # Each worker gets its own instance of the frozen engine. Instrument its
    # per-genome score and archive-admission calls without modifying the original
    # module or waiting for its generation/checkpoint callbacks.
    path = LEGACY / "nsga_control.py"
    module = importlib.util.spec_from_file_location("_target_nsga_engine", path)
    engine = importlib.util.module_from_spec(module)
    module.loader.exec_module(engine)
    score = engine.scored
    store = engine.store_candidate
    original_retime = engine.retime
    original_lp = engine.linprog
    active_batch = None

    def inspect_times(batch, times, source):
        # Placement and a relaxed epigraph LP can already supply a complete
        # physical timetable, before the objective's final tightening pass.
        monitor.observations[source] = monitor.observations.get(source, 0) + 1
        physical_return = max(times[i] + batch.actions[i].duration for i in batch.returns)
        if time.monotonic() >= monitor.deadline or not monitor.possible(physical_return):
            return
        try:
            candidate = batch.schedule(times)
            measured = monitor.physical(candidate)
        except (ValueError, IndexError, KeyError, StopIteration, AssertionError):
            return
        if monitor.consider(candidate, source, physical=measured):
            raise TargetFound

    def retime(batch, level, deadline):
        nonlocal active_batch
        inspect_times(batch, batch.initial, "nsga_decoded_placement")
        active_batch = batch
        try:
            return original_retime(batch, level, deadline)
        finally:
            active_batch = None

    def timing_lp(*args, **kwargs):
        answer = original_lp(*args, **kwargs)
        if answer.success:
            inspect_times(active_batch, answer.x[:len(active_batch.actions)].tolist(), "nsga_retiming_lp")
        return answer

    def evaluate(candidate, case):
        measured, point = score(candidate, case)
        if monitor.consider(candidate, "nsga_individual", physical=measured):
            raise TargetFound
        return measured, point

    def insert(front, candidate, measured, genome):
        # An unverified tentative point must never evict a certified timeout incumbent.
        prospective = list(front)
        if not store(prospective, candidate, measured, genome):
            return False
        if candidate is monitor.initial and monitor.initial_certificate:
            prospective[-1].update(native_validation=monitor.initial_certificate,
                                   verified_time_seconds=float(monitor.spec["preparation_seconds"]))
            front[:] = prospective
            return True
        if time.monotonic() >= monitor.deadline:
            return False
        rows = monitor.verification(candidate, measured)
        if rows is None or time.monotonic() > monitor.deadline:
            return False
        prospective[-1].update(native_validation=rows, verified_time_seconds=monitor.elapsed())
        front[:] = prospective
        return True

    engine.scored = evaluate
    engine.store_candidate = insert
    engine.retime = retime
    engine.linprog = timing_lp
    search_spec = dict(spec)
    search_spec.pop("cell_dir", None)  # Front and population are in each atomic endpoint.
    try:
        return engine.run(method, schedule, assignment, search_spec, monitor.deadline, monitor.remember)
    except TargetFound:
        return monitor.hit_result()


def run(method, schedule, assignment, spec, deadline, checkpoint=None):
    """Return the exact hit schedule, or this method's own timely feasible incumbent."""
    monitor = Monitor(method, spec, deadline, checkpoint)
    previous = spec.get("resume_record") or {}
    try:
        if previous.get("target_hit"):
            if previous["reference_fA"] != monitor.target or previous["time_limit_seconds"] != monitor.limit:
                raise ValueError("Resume points to another long-budget reference")
            return previous, schedule, assignment
        measured = monitor.physical(schedule)
        cert = monitor.registered_initial(schedule)
        if cert and monitor.possible(measured["cmax"]):
            at = float(spec["preparation_seconds"])
            if at > monitor.limit:
                raise ValueError("Common initial input was prepared after the reference cutoff")
            monitor.accept_hit(schedule, measured, "shared_certified_initial", cert, at)
            return monitor.hit_result()
        if monitor.consider(schedule, "resumed_endpoint" if previous else "initial", physical=measured):
            return monitor.hit_result()
        initial_record = dict(previous or dict(stage=method, valid=True, metrics=measured, method=method,
                                               stop_reason="validated_input"))
        initial_record.update(monitor.fields())
        if cert:
            initial_record["native_validation"] = cert
            initial_record["best_verified_time_seconds"] = float(spec["preparation_seconds"])
        monitor.latest = (initial_record, schedule, assignment)
        monitor.remember(*monitor.latest)
        # Expose only the limit and target to control code. The reference
        # schedule, secondary score and observed phase history are unavailable.
        search_spec = dict(spec, reference={k: v for k, v in spec["reference"].items()
                          if k in ("T_R", "fA_R", "A_max_s", "registered_latest_handoff_seconds",
                                   "registered_total_budget_seconds")})
        if time.monotonic() >= monitor.deadline:
            result = monitor.latest
        elif method == "nsga2":
            result = nsga(method, schedule, assignment, search_spec, monitor)
        else:
            from target_native import run_native
            result = run_native(method, schedule, assignment, search_spec, monitor.deadline, monitor.remember, monitor)
        if monitor.hit is not None:
            return monitor.hit_result()
        record, sched, values = result
        search_reason = record["stop_reason"]
        # Native cleanup, front export and final materialization may finish after
        # the cutoff. Only use an earlier verified checkpoint in that situation.
        late = time.monotonic() > monitor.deadline
        if late:
            record, sched, values = monitor.latest
        elif method == "nsga2" and values:
            winner = next((item for item in values["front"] if item["schedule"] == sched), None)
            if winner:
                record = dict(record, native_validation=winner["native_validation"],
                              best_verified_time_seconds=winner["verified_time_seconds"])
        elif monitor.latest and monitor.latest[1] == sched:
            record = dict(record)
            for key in ("native_validation", "best_verified_time_seconds"):
                if monitor.latest[0].get(key) is not None:
                    record[key] = monitor.latest[0][key]
        near_deadline = monitor.deadline - time.monotonic() <= .05
        timed = late or (near_deadline and search_reason in ("wall_limit", "timelimit", "time_limit",
                                                             "deadline", "wall_time_limit", "timelimit_during_lift"))
        reason = "time_limit" if timed else "natural_exhausted"
        return (dict(record, **monitor.fields()) | dict(stop_reason=reason, search_stop_reason=search_reason,
                    evaluation_seconds=min(monitor.elapsed(), monitor.limit),
                    censor_at_seconds=(monitor.limit if timed else None),
                    checkpoint_observed_wall_seconds=monitor.elapsed(), cell_finished=True),
                sched, values)
    finally:
        monitor.close()
