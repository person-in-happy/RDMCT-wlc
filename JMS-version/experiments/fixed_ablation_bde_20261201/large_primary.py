"""SCIP event-order neighborhoods for the complete front-first E6 batch."""
from collections import defaultdict
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import tempfile
import time
import sys

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
LARGE = JMS / "experiments/table2_large_20261201"
REPACK = JMS / "experiments/scale75_repack_20261118"
sys.path[:0] = [str(LARGE), str(REPACK), str(JMS / "tools")]
from large_endpoints import build_primary, make_packing, metrics
from audit_large import audit_schedule
sys.path.insert(0, str(REPACK))
from neighborhood import WindowSearch, window_sequence
from patterns import travel
from search import fixed_timing, flexible_blocks
from scip_imports import scip


PREP_S = 90
PREP_LEVELS = ("timing", "VTR", "locks", "all")
SWEEPS = ((560, 100, False), (760, 140, True), (960, 180, False), (1120, 210, True))


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return hashlib.sha256(packed(value)).hexdigest()


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(packed(value))
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def selector(m, arm, seed):
    if arm in ("scip", "scip_default", "preparation"):
        return None, None
    sys.path.insert(0, str(JMS / "experiments/component_gap_restore_20261119"))
    from component import POLICIES, policy_on_cpu
    name = {"hem": "hem_spbs", "no_spbs": "full"}.get(arm, arm)
    policy = POLICIES[name]
    return policy_on_cpu(m, policy[0], policy, seed, 1)


def released(resource, level):
    if level == "timing":
        return False
    if resource == "VTR" or level == "all":
        return True
    return level == "locks" and resource.startswith(("U", "L"))


class ScipWindow(WindowSearch):
    """The CP window's resource disjunctions written as bounded linear MILP rows.

    A full, feasible batch supplies all routes, chamber visits and carrier
    assignments. Only a bounded portion of its resource order is reopened.
    Its dual bound is local to that window.
    """

    def solve(self, previous, lo, hi, band, seconds, arm, seed, level="all", log=None):
        ref = [round(x) for x in previous]
        if any(abs(a - b) > 2e-5 for a, b in zip(ref, previous)):
            raise ValueError("The event-order MILP requires an integer-second starting schedule.")
        upper = self.finish(ref)
        region = [-1 if x < lo else 1 if x >= hi else 0 for x in ref]
        span = hi - lo
        m = scip.Model("E6_batch_event_order")
        m.hideOutput()
        if log:
            m.setLogfile(str(log))
        try:
            return self._optimize(m, ref, upper, region, lo, hi, span, band, seconds, arm, seed, level, log)
        finally:
            m.freeProb()

    def _optimize(self, m, ref, upper, region, lo, hi, span, band, seconds, arm, seed, level, log):
        m.setIntParam("parallel/maxnthreads", 1)
        m.setIntParam("lp/threads", 1)
        m.setIntParam("randomization/randomseedshift", seed)
        m.setIntParam("timing/clocktype", 2)
        m.setRealParam("limits/memory", 1200)
        m.setRealParam("limits/gap", 0.)
        m.setRealParam("numerics/feastol", 1e-8)
        shift = m.addVar("suffix_advance", vtype="I", ub=span)
        hints = [(shift, 0)]
        starts, limits, moving = [], [], {}
        for i, (t, part) in enumerate(zip(ref, region)):
            if part < 0:
                x, bounds = t, (t, t)
            elif part > 0:
                x, bounds = t-shift, (t-span, t)
                if t < span:
                    m.addCons(shift <= t)
            else:
                a = max(0, lo-200)
                b = min(hi+200, int(self.cfg.horizon-self.tails[i]))
                x = m.addVar(f"time_{i}", vtype="I", lb=a, ub=b)
                moving[i] = x
                bounds = (a, b)
                hints.append((x, t))
            starts.append(x)
            limits.append(bounds)

        def precede(i, j, distance):
            if region[i] == region[j] != 0:
                if ref[i]+distance > ref[j]:
                    raise ValueError("Frozen routes are infeasible")
            elif limits[i][1]+distance > limits[j][0]:
                m.addCons(starts[j] >= starts[i]+distance)

        for a, b, lag in sorted(self.edges):
            precede(a, b, lag)
        binaries = defaultdict(int)
        for resource, items in sorted(self.resources.items()):
            robot = resource in ("ATR", "VTR")
            def location(item):
                return self.actions[item[0]].location if robot else resource

            def gap(left, right):
                if not robot:
                    return left[2]
                first, last = self.actions[left[0]], self.actions[right[0]]
                return left[2] + int(travel(self.cfg, resource, first.location, last.location, last.kind))

            before, mid, after = [], [], []
            for item in sorted(items, key=lambda e:(ref[e[0]], e[0])):
                (before, mid, after)[region[item[0]]+1].append(item)
            latest = {}
            def follow(item):
                for group in latest.values():
                    for left in group:
                        precede(left[1], item[0], gap(left, item))

            for item in before:
                follow(item)
                latest[location(item)] = [item]
            for k, right in enumerate(mid):
                follow(right)
                a, b, _ = right
                for left in mid[:k]:
                    c, d, _ = left
                    f, r = gap(left, right), gap(right, left)
                    if not released(resource, level) or ref[a]-ref[c] > band or limits[b][0]+r > limits[c][1]:
                        precede(d, a, f)
                        continue
                    if limits[d][1]+f <= limits[a][0]:
                        continue
                    # Separate forward/reverse implications with local bounds.
                    # The submitted seed selects forward for every introduced binary.
                    mf = max(0, limits[d][1]+f-limits[a][0])
                    mr = max(0, limits[b][1]+r-limits[c][0])
                    var = m.addVar(f"order_{resource.replace(' ', '_')}_{c}_{a}", vtype="B")
                    hints.append((var, 1))
                    binaries[resource] += 1
                    m.addCons(starts[a] >= starts[d]+f-mf*(1-var))
                    m.addCons(starts[c] >= starts[b]+r-mr*var)
            groups = defaultdict(list)
            for item in mid:
                groups[location(item)].append(item)
            latest.update(groups)
            for item in after:
                follow(item)
                latest[location(item)] = [item]

        obj = m.addVar("Cmax", lb=0, ub=upper, vtype="I", obj=1.)
        hints.append((obj, upper))
        for i in self.returns:
            m.addCons(obj >= starts[i]+int(self.actions[i].duration))
        init = m.createSol()
        for var, val in hints:
            m.setSolVal(init, var, val)
        if not m.checkSol(init, original=True, completely=True, printreason=False) or not m.addSol(init):
            raise ValueError("SCIP rejected the physically feasible E6 warm start")
        lp_sha = None
        if log:
            with tempfile.NamedTemporaryFile(dir=Path(log).parent, suffix=".lp", delete=False) as temp:
                path = Path(temp.name)
            try:
                m.writeProblem(str(path), verbose=False)
                lp_sha = hashlib.sha256(path.read_bytes()).hexdigest()
            finally:
                path.unlink(missing_ok=True)
        agent, weights = selector(m, arm, seed)
        incumbents = []
        primal_events = []
        def observe():
            best = m.getBestSol()
            if best is None:
                return
            value = m.getSolVal(best, obj)
            if value >= (primal_events[-1]["upper"] if primal_events else upper) - 1e-5:
                return
            native_at = m.getSolvingTime()
            advance = round(m.getSolVal(best, shift))
            cand = [t if part < 0 else t-advance if part > 0 else round(m.getSolVal(best, moving[i]))
                    for i, (t, part) in enumerate(zip(ref, region))]
            check = self.finish(cand)
            if abs(check - value) > 1e-5:
                # The incumbent's Cmax slack can exceed its physical return.
                if check > value + 1e-5:
                    raise ValueError("SCIP makespan understates the decoded return")
            primal_events.append(dict(upper=check, native_s=native_at, wall_s=time.monotonic()-started))
            incumbents.append(cand)

        class Capture(scip.Eventhdlr):
            def eventinit(self):
                self.model.catchEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND, self)
            def eventexit(self):
                self.model.dropEvent(scip.SCIP_EVENTTYPE.BESTSOLFOUND, self)
            def eventexec(self, event):
                observe()

        m.includeEventhdlr(Capture(), "batch_incumbents", "Strictly better product-return schedules")
        model_size = (m.getNVars(), m.getNConss())
        # Include model assembly and policy setup in the enclosing deadline.
        limit = seconds() if callable(seconds) else float(seconds)
        if limit <= .01:
            return ref, dict(status="assembly_at_deadline", pdi=None, native_s=0., events=[], calls=0)
        m.setRealParam("limits/time", limit)
        started = time.monotonic()
        m.optimize()
        observe()
        native_s = m.getSolvingTime()
        telemetry = agent.get_telemetry() if agent else None
        if str(m.getStatus()) in ("infeasible", "inforunbd", "unbounded"):
            raise ValueError("A warmstarted E6 window was reported infeasible")
        return (incumbents[-1] if incumbents else ref), dict(
            status=str(m.getStatus()), model_size=model_size, movable=region.count(0), alternatives=dict(binaries),
            budget_s=limit, native_s=native_s, pdi=m.getPrimalDualIntegral(), local_dual=m.getDualbound(),
            local_primal=m.getPrimalbound(), calls=telemetry["callback_calls"] if telemetry else 0,
            telemetry=telemetry, weight_sha256=weights["sha256"] if weights else None,
            nodes=m.getNTotalNodes(), lp_sha256=lp_sha, events=primal_events, incumbent_starts=incumbents,
            optimizing_start=started)


def physical(cfg, blocks, starts):
    schedule = fixed_timing(cfg, blocks, starts).schedule(starts)
    proof = audit_schedule(schedule, asdict(cfg))
    if abs(metrics(schedule)["cmax"] - proof["f_A"]) > 2e-4:
        raise ValueError("Physical replay disagrees with product-return makespan")
    return schedule


def preparation(cfg, raw, seed, allowance, logdir):
    """Nested release of VTR, load-lock and remaining resource orders."""
    begin = time.monotonic()
    pack = make_packing(cfg)
    blocks = flexible_blocks(pack, raw["plan"])
    problem = ScipWindow(cfg, blocks)
    starts = raw["starts"]
    notes = []
    for j, level in enumerate(PREP_LEVELS):
        # Each level gets one quarter of total preparation wall time, using
        # the same sweep as the other three. Short optimal solves release time
        # for later windows instead of idling with an incumbent.
        deadline = begin+allowance*(j+1)/len(PREP_LEVELS)
        windows = window_sequence(problem.finish(starts), 560, bool(j % 2))
        for k, (lo, hi) in enumerate(windows):
            left = deadline-time.monotonic()
            if left < .08:
                break
            window_end = time.monotonic()+left/(len(windows)-k)
            proposed, rec = problem.solve(starts, lo, hi, 100, lambda: window_end-time.monotonic(),
                                          "preparation", seed, level=level)
            events = rec.pop("incumbent_starts", [])
            start = rec.pop("optimizing_start", None)
            eligible = [xs for e,xs in zip(rec["events"],events) if start+e["wall_s"] <= deadline]
            rejected = []
            for xs in reversed(eligible):
                if problem.finish(xs) >= problem.finish(starts):
                    break
                try:
                    physical(cfg, blocks, xs)
                except ValueError as exc:
                    rejected.append(dict(f_A=problem.finish(xs), reason=str(exc)))
                    continue
                starts = xs
                break
            notes.append(dict(level=level, lo=lo, hi=hi, f_A=problem.finish(starts),
                              status=rec["status"], native_s=rec["native_s"], rejected=rejected))
    doc = physical(cfg, blocks, starts)
    return dict(schedule=doc, starts=starts, plan=raw["plan"], levels=notes)


def run_e6(ctx):
    """Run the E6 first-stage arm. The enclosing controller charges wall time."""
    statepath = ctx.out/"e6_state.json"
    folder = ctx.out/"A_windows"
    folder.mkdir(parents=True, exist_ok=True)
    if statepath.exists():
        state = read(statepath)
    else:
        def baseline():
            schedule, meta = build_primary(ctx.cfg, width=4)
            audit_schedule(schedule, asdict(ctx.cfg))
            return dict(schedule=schedule, plan=meta["plan"], starts=meta["starts"])
        raw, _ = ctx.prepare_shared("e6_beam4", baseline)
        ctx.observe(raw["schedule"], "A_raw")
        prep = raw
        if ctx.arm != "no_spbs":
            prep, _ = ctx.prepare_shared("e6_spbs", lambda: preparation(ctx.cfg, raw, ctx.seed,
                min(PREP_S, .12*ctx.stage_a_s), folder))
            ctx.observe(prep["schedule"], "A_spbs")
        state = dict(plan=prep["plan"], starts=prep["starts"], sweep=0, window=0, bounds=None,
                     last_f_A=metrics(prep["schedule"])["cmax"])
        save(statepath, state)
    blocks = flexible_blocks(make_packing(ctx.cfg), state["plan"])
    problem = ScipWindow(ctx.cfg, blocks)
    while ctx.budget_until(ctx.stage_a_s) > .1:
        j = state["sweep"]
        width, band, reverse = SWEEPS[j % len(SWEEPS)]
        if not state["bounds"]:
            state["bounds"] = window_sequence(problem.finish(state["starts"]), width, reverse)
            save(statepath, state)
        k = state["window"]
        lo, hi = state["bounds"][k]
        name = f"s{j:03d}_w{k:03d}"
        receipt = folder/(name+".json")
        signature = fingerprint((state["starts"], state["plan"], lo, hi, band, ctx.arm, ctx.seed))
        if receipt.exists():
            rec = read(receipt)
            if rec["input"] != signature:
                raise ValueError("E6 window receipt has a different initial structure or settings")
        else:
            t0 = time.monotonic()
            elapsed0 = ctx.elapsed()
            # Use repeated fixed-size windows until the common cumulative deadline.
            # Increasing sweep width changes the search space independently of scores.
            slice_s = min((18, 24, 32, 40)[j % len(SWEEPS)], ctx.budget_until(ctx.stage_a_s))
            _, result = problem.solve(state["starts"], lo, hi, band,
                lambda: min(t0+slice_s-time.monotonic(), ctx.budget_until(ctx.stage_a_s)),
                ctx.arm, ctx.seed, log=folder/(name+".log"))
            poses = result.pop("incumbent_starts", [])
            start = result.pop("optimizing_start", None)
            accepted = []
            rejected = []
            for e, xs in zip(result["events"],poses):
                at = elapsed0+(start-t0)+e["wall_s"]
                if at > ctx.stage_a_s or problem.finish(xs) >= (accepted[-1]["f_A"] if accepted else state["last_f_A"])-1e-5:
                    continue
                try:
                    sched = physical(ctx.cfg, blocks, xs)
                except ValueError as exc:
                    rejected.append(dict(at=at, f_A=problem.finish(xs), reason=str(exc)))
                    continue
                measured = metrics(sched)
                ctx.observe(sched, "A_window", at=at, detail=dict(window=name, local_bound_scope="event-order window"))
                accepted.append(dict(at=at, starts=xs, f_A=measured["cmax"], f_B=measured["secondary"]))
            rec = dict(input=signature, lo=lo, hi=hi, band=band, scope="local event-order window",
                       started=elapsed0, finished=ctx.elapsed(), solver=result,
                       rejected=rejected, terminal=accepted[-1] if accepted else None)
            save(receipt, rec)
        if rec["terminal"]:
            state["starts"] = rec["terminal"]["starts"]
            state["last_f_A"] = rec["terminal"]["f_A"]
        state["window"] += 1
        if state["window"] == len(state["bounds"]):
            state.update(window=0, sweep=j+1, bounds=None)
        save(statepath, state)
