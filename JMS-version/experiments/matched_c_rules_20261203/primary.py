"""One global front-first makespan search with the original 1% switching rule."""
from contextlib import contextmanager
from dataclasses import asdict, replace
import hashlib
import json
import math
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

import psutil

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "fixed_ablation_bde_20261201"))
from native_primary import capacity, checked_output, native_values, policy, strengthen
from trial import TOL, audit_schedule, digest, metrics, native, read, save
from verified_primary import Decisions

GAP = .01
GIB = 1024 ** 3


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


@contextmanager
def guarded_build(n):
    """Stop a native model build before exhausting host memory, including before presolve."""
    available = psutil.virtual_memory().available
    # Large-instance row verification also reserves 3 GiB before allocating a model.
    reserve = 3 * GIB if n >= 50 else GIB
    if available <= reserve:
        raise MemoryError(f"Available RAM {available / GIB:.2f} GiB; reserve {reserve / GIB:.2f} GiB")
    native_class = native.scip.Model

    class CheckedModel(native_class):
        allocations = 0

        def check_room(self):
            self.allocations += 1
            if self.allocations % 2048 == 0 and psutil.virtual_memory().available <= reserve:
                raise MemoryError("Host reached the memory reserve while constructing the full native model")

        def addVar(self, *args, **kwargs):
            self.check_room()
            return super().addVar(*args, **kwargs)

        def addCons(self, *args, **kwargs):
            self.check_room()
            return super().addCons(*args, **kwargs)

    with patch.object(native.scip, "Model", CheckedModel):
        yield


def run(folder, case, seed, arm, cfg, warm_schedule, lower, budget_s=None,
        warm_values=None, pause_file=None):
    """Return the best verified makespan endpoint, charging only the optimize call.

    budget_s is the total stage-A allowance across attempts after initialization.
    The same worker must exclusively own folder. A restart restores the incumbent,
    valid dual bound and previous solver time; SCIP then builds a fresh tree.
    """
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    cfg = native.Config(**cfg) if isinstance(cfg, dict) else cfg
    initial = audit_schedule(warm_schedule, cfg)
    upper = float(initial["f_A"])
    if not 0 < lower <= upper + TOL or (budget_s is not None and budget_s < 0):
        raise ValueError("Invalid initial global bound or solver-time allowance")
    arm = "scip" if arm == "scip_default" else arm
    identity = dict(case=case, seed=seed, arm=arm, config=fingerprint(asdict(cfg)),
                    warm=fingerprint(warm_schedule), lower=lower, gap=GAP,
                    budget_s=budget_s, source_sha256=digest(Path(__file__)))
    state_path = folder / "primary_state.json"
    if state_path.exists():
        state = read(state_path)
        if state["identity"] != identity:
            raise ValueError("Resume inputs, protocol or budget differ")
    else:
        path = folder / "warm.json.gz"
        save(path, warm_schedule)
        state = dict(identity=identity, lower=lower, f_A=upper, used_s=0.,
                     schedule_path=str(path), schedule_sha256=digest(path), calls=0,
                     attempt=0, status="ready")
        save(state_path, state)
    if digest(Path(state["schedule_path"])) != state["schedule_sha256"]:
        raise ValueError("Saved incumbent checksum mismatch")
    if state["status"] in ("gap_met", "time_limit"):
        return state
    clock_file = folder / "solver_clock.json"
    if clock_file.exists():
        beat = read(clock_file)
        if beat["attempt"] == state["attempt"]:
            state["used_s"] = max(state["used_s"], beat["used_s"])
    def finish(status, **fields):
        state.update(status=status, **fields)
        save(state_path, state)
        return state
    def gap_met():
        return state["f_A"] <= (1. + GAP) * state["lower"] + 1e-7
    if gap_met():
        return finish("gap_met")
    if budget_s is not None and state["used_s"] >= budget_s - 1e-6:
        return finish("time_limit")
    if pause_file and Path(pause_file).exists():
        return finish("paused")
    state["attempt"] += 1
    attempt = folder / f"attempt_{state['attempt']:04d}"
    attempt.mkdir(exist_ok=True)
    finish("building")
    cap = math.ceil(upper)
    dimensions = capacity(cfg, cap)
    domain = replace(cfg, max_pairs=dimensions["pairs"], max_cycles=dimensions["cycles"])
    if state["schedule_path"] == str(folder / "warm.json.gz") and warm_values is not None:
        vals = native.quadratic.cell.values(Path(warm_values)) if isinstance(warm_values, (str, Path)) else warm_values
    else:
        vals = native_values(read(Path(state["schedule_path"])), cfg)
    n = sum(sum(port.values()) for port in cfg.load_ports.values())
    before_build_rss = psutil.Process().memory_info().rss
    try:
        with guarded_build(n):
            x = native.model.Integrated(domain)
            strengthen(x, dimensions, warm_schedule, cap)
    except MemoryError as exc:
        return finish("resource_limit", error=str(exc), candidate_dimensions=dimensions)
    m = x.model
    decisions = None
    stopclock = threading.Event()
    beat_thread = None
    base = state["used_s"]
    prior_calls = state["calls"]
    started = None
    def elapsed():
        return base + (time.perf_counter() - started if started is not None else 0.)
    def charged():
        return elapsed() if budget_s is None else min(budget_s, elapsed())
    def heartbeat():
        while not stopclock.is_set():
            save(clock_file, dict(attempt=state["attempt"], used_s=charged()))
            remaining = budget_s - elapsed() if budget_s is not None else math.inf
            if remaining <= 0 or (pause_file and Path(pause_file).exists()):
                m.interruptSolve()
                return
            stopclock.wait(min(.5, remaining))
    try:
        left = None if budget_s is None else budget_s - base
        # The Windows SCIP clock reports whole seconds. Enforce the real cutoff
        # on perf_counter and leave SCIP a one-second safety stop.
        safety_limit = math.ceil(left) + 1 if left is not None else None
        native.quadratic.cell.scip_settings(m, dict(n=n, seed=seed, seconds=safety_limit, gap=GAP), attempt)
        if n >= 50:
            room_mb = max(1., (psutil.virtual_memory().available - 3 * GIB) / 1024**2)
            # PySCIPOpt 6.1 does not expose SCIP's memory statistic before
            # solving. Charge the process growth since construction instead.
            current_mb = max(0., psutil.Process().memory_info().rss - before_build_rss) / 1024**2
            m.setRealParam("limits/memory", current_mb + room_mb)
        m.addCons(x.cmax >= state["lower"] - 1e-7, name="verified_global_lower")
        m.setObjective(x.cmax, "minimize")
        if not m.addSol(native.quadratic.cell.attach(x, vals)):
            raise ValueError("Native SCIP rejected the verified input assignment")
        agent, metadata = policy(m, arm, seed)
        decisions = Decisions(agent, attempt)
        save(attempt / "model.json", dict(input=identity, cap=cap, dimensions=dimensions,
                                         rows=x.original_dimensions, policy=metadata))
        scip = native.scip
        last_save = -math.inf
        def snapshot(force=False):
            nonlocal last_save
            now = elapsed()
            if budget_s is not None and now > budget_s:
                return
            sol = m.getBestSol()
            improved = sol is not None and m.getSolObjVal(sol) < state["f_A"] - 1e-7
            if not force and not improved and now - last_save < 3.:
                return
            if improved:
                try:
                    schedule = checked_output(x, sol, cfg)
                except (AssertionError, ValueError) as exc:
                    with (attempt / "rejected.txt").open("a", encoding="utf8") as rejected:
                        print(exc, file=rejected)
                else:
                    objective = metrics(schedule)["cmax"]
                    if objective < state["f_A"] - 1e-7:
                        path = attempt / f"incumbent_{time.time_ns()}.json.gz"
                        save(path, schedule)
                        state.update(f_A=objective, schedule_path=str(path), schedule_sha256=digest(path))
            dual = m.getDualbound()
            if state["lower"] < dual <= state["f_A"] + 1e-7:
                state["lower"] = min(dual, state["f_A"])
            state["used_s"] = charged()
            if agent is not None:
                state["calls"] = prior_calls + decisions.calls
            save(state_path, state)
            last_save = now
        class Observer(scip.Eventhdlr):
            events = (scip.SCIP_EVENTTYPE.BESTSOLFOUND | scip.SCIP_EVENTTYPE.DUALBOUNDIMPROVED |
                      scip.SCIP_EVENTTYPE.NODESOLVED | scip.SCIP_EVENTTYPE.LPSOLVED)
            def eventinit(self):
                self.model.catchEvent(self.events, self)
            def eventexit(self):
                self.model.dropEvent(self.events, self)
            def eventexec(self, event):
                snapshot()
                if (budget_s is not None and elapsed() >= budget_s) or (pause_file and Path(pause_file).exists()):
                    self.model.interruptSolve()
        m.includeEventhdlr(Observer(), "verified_frontier", "Persist validated incumbent and dual frontier")
        if pause_file and Path(pause_file).exists():
            return finish("paused")
        finish("solving")
        started = time.perf_counter()
        beat_thread = threading.Thread(target=heartbeat, daemon=True)
        beat_thread.start()
        m.optimize()
        wall_used = elapsed()
        # Post-solve verification and telemetry are offline. A late return cannot
        # introduce a solution found beyond the original time cutoff.
        snapshot(force=True)
        stopclock.set()
        beat_thread.join()
        state["used_s"] = wall_used if budget_s is None else min(wall_used, budget_s)
        native_status = str(m.getStatus())
        stats = attempt / "native_statistics.json"
        m.writeStatisticsJson(str(stats))
        statistics = read(stats)
        # SCIP omits the entire selector table when a short budget ends in
        # presolve, before even the root node or a cut-selection round.
        if "cutsel" not in statistics and (m.getNTotalNodes() or decisions.calls):
            raise RuntimeError("Missing native selector statistics after tree processing")
        plugins = statistics.get("cutsel", {}).get("plugins", {})
        dispatch = decisions.finish()
        count = sum(entry["calls"] for entry in plugins.values()) if agent is None else decisions.calls
        if agent is not None and plugins.get("manuscript_cutsel", {}).get("calls", 0) != count:
            raise RuntimeError("SCIP plugin statistics disagree with policy callbacks")
        state["calls"] = prior_calls + count
        save(attempt / "dispatch.json", dict(native_status=native_status, direct=dispatch,
             plugins=plugins, native_statistics_sha256=digest(stats),
             cut_decisions_sha256=digest(attempt / "cut_decisions.csv"), solver_s=m.getSolvingTime(),
             optimization_wall_s=wall_used-base, processed_nodes=m.getNTotalNodes()))
        save(clock_file, dict(attempt=state["attempt"], used_s=state["used_s"]))
        if gap_met():
            return finish("gap_met", native_status=native_status)
        if budget_s is not None and (wall_used >= budget_s or native_status == "timelimit"):
            return finish("time_limit", native_status=native_status)
        if native_status == "userinterrupt" and pause_file and Path(pause_file).exists():
            return finish("paused", native_status=native_status)
        if native_status == "memlimit":
            return finish("resource_limit", native_status=native_status)
        raise RuntimeError(f"Native primary returned {native_status} without certified 1% gap or budget stop")
    finally:
        stopclock.set()
        if beat_thread is not None:
            beat_thread.join()
        if decisions is not None and not decisions.file.closed:
            decisions.file.close()
        m.freeProb()
