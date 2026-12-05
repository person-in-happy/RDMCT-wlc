"""Physical upper bounds and fixed-handoff retiming for the large Table 2 grid."""
from collections import defaultdict
from copy import deepcopy
import math
from pathlib import Path
import sys
import time


HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "pareto75_thesis_20261119"))
from large75 import Config, Packing, Retiming, single_thread_lp, validate
from run_experiments import ports
from timing import BatchTiming
from patterns import Pattern, travel
from seed import normalize_schedule
sys.path.insert(0, str(HERE.parent / "square_residence_20261125"))
from score import metrics, physical_lower


def make_config(n, recipe):
    if recipe not in ("4x1", "2x2", "mixed"):
        raise ValueError(f"Unknown recipe {recipe}")
    return Config(load_ports=ports(n, recipe), cleaning_interval=10, dummy_count=8,
                  horizon=100000, source="dual", vtr_hand_policy="clean_dirty")


class _WindowPattern(Pattern):
    def at_chamber(self):
        super().at_chamber()
        self.route_edges = tuple(self.edges)


def make_packing(cfg):
    packing = Packing(cfg)
    packing.choices.setdefault("4x1", [])
    packing.choices.setdefault("2x2", [])
    for (k, ch) in list(packing.patterns):
        mode, products = packing.groups[k] if k < packing.n else ("clean", [])
        packing.patterns[k, ch] = _WindowPattern(cfg, mode, ch, products)
    return packing


def primary_from_plan(packing, plan):
    begin = time.perf_counter()
    batch = BatchTiming(packing, plan)
    lp = Retiming(batch, 0)
    fit = single_thread_lp(lp.primary, A_ub=lp.matrix, b_ub=lp.rhs,
                           bounds=lp.limits, method="highs")
    if not fit.success:
        raise ValueError(f"Fixed-order primary retiming failed: {fit.message}")
    starts = fit.x[:lp.n].round(8).tolist()
    schedule = batch.schedule(starts)
    score = metrics(schedule)
    if abs(score["cmax"] - fit.fun) > 1e-4 or not schedule["validation"]["valid"]:
        raise ValueError("Physical replay disagrees with fixed-order primary LP")
    return schedule, dict(plan=list(map(list, plan)), starts=starts, score=score,
                          fixed_order_lower=float(fit.fun), timing_s=time.perf_counter()-begin,
                          maximum_event_end=max(e["end"] for e in schedule["events"] + schedule["cycles"]))


def build_primary(cfg, width=4):
    if width < 1:
        raise ValueError("Beam width must be positive")
    begin = time.perf_counter()
    packing = make_packing(cfg)
    try:
        beam = [()]
        for _ in range(packing.n):
            beam = packing.advance(beam, width)
        schedule, info = primary_from_plan(packing, beam[0])
    finally:
        packing.conflicts.cache_clear()
    info.update(beam_width=width, build_s=time.perf_counter()-begin)
    return schedule, info


def _exposure_key(cycle):
    return f"exposure_{cycle['chamber']}_{cycle['index']}"


def _clocked_schedule(initial, clocks):
    """Recover all physical clocks from the optimizer's active event starts."""
    out = deepcopy(initial)
    cfg = Config(**out["config"])
    events = {}
    for e in out["events"]:
        width = e["end"] - e["start"]
        e["start"] = clocks[e["name"]]
        e["end"] = e["start"] + width
        events[e["name"]] = e
    for c in out["cycles"]:
        duration = c["end"] - c["start"]
        c["start"] = clocks[_exposure_key(c)]
        c["end"] = c["start"] + duration
    for j in out["jobs"]:
        for step, key in (("load", "load"), ("unload", "unload")):
            event = events[f"{key}_{j['pair']}"]
            j[step+"_start"], j[step+"_end"] = event["start"], event["end"]
        first, last = ("origin_pick","origin_put") if j["product"] else ("source_pick","destination_put")
        j["loan_start"] = events[j["name"]+"_"+first]["start"]
        j["loan_end"] = events[j["name"]+"_"+last]["end"]
    out["cmax"] = max(j["loan_end"] for j in out["jobs"] if j["product"])
    out = normalize_schedule(cfg, out)
    out["validation"] = validate(out)
    if not out["validation"]["valid"]:
        raise ValueError("Fixed-handoff replay: " + repr(out["validation"]["errors"][:4]))
    out.update(model_scope="large_grid_fixed_handoff_retiming", primary_bound=None,
               primary_gap=None, global_optimality_claim=False, original_model_check=False)
    return out


class _ActiveRetiming:
    """Projection of fixed native decisions to active events; every retained row is necessary.

    Product and support identities, occupancy, chamber sides, cleaning, resource order
    and hand assignments come from the physically checked Stage A witness. Assign its
    interchangeable LL slots once by chronological first fit. Nonadjacent redundant
    robot-order rows may be omitted, so only the dual bound and replayed primal count.
    Same-pair synchronization remains a binary choice in both the primal and the bound.
    """
    def __init__(self, initial):
        from scip_imports import scip
        self.scip = scip
        self.initial = initial
        self.cfg = cfg = Config(**initial["config"])
        if cfg.source != "dual" or cfg.vtr_hand_policy != "clean_dirty":
            raise ValueError("The projection uses the Table 2 dual-source, clean/dirty routing model")
        self.initial_score = metrics(initial)
        self.model = m = scip.Model("Table2_active_fixed_handoff")
        m.hideOutput()
        m.setIntParam("parallel/maxnthreads", 1)
        m.setIntParam("lp/threads", 1)
        m.setIntParam("randomization/randomseedshift", 1)
        m.setRealParam("limits/memory", 1024)
        m.setRealParam("numerics/feastol", 1e-8)
        self.rows = {}
        self.t, self.duration, self.warm = {}, {}, {}
        self.jobs = {j["name"]:j for j in initial["jobs"]}
        self.events = {e["name"]:e for e in initial["events"]}
        self.cycles = {(c["chamber"],c["index"]):c for c in initial["cycles"]}
        self.by_pair = defaultdict(list)
        for c in initial["cycles"]:
            for p in c["pairs"]:
                self.by_pair[p].append(c)
        for e in initial["events"]:
            d = cfg.rotation if e["kind"] == "rotate" else cfg.atr_handling if e["robot"]=="ATR" else cfg.handling
            self.clock(e["name"], e["start"], e["end"], d)
        for c in initial["cycles"]:
            d = {"4x1":cfg.full_time, "2x2":cfg.mix_time, "clean":cfg.cleaning_time}[c["mode"]]
            self.clock(_exposure_key(c), c["start"], c["end"], d)
        self.sync = 0
        self.slot_assignment = {}
        self.chambers()
        self.robots()
        self.routes()
        for (a,b),lag in self.rows.items():
            m.addCons(self.t[b] >= self.t[a]+lag)
        self.add_objective()

    def variable(self, name, value, **options):
        v = self.model.addVar(name=name, **options)
        self.warm[v.name] = value
        return v

    def clock(self, key, start, end, d):
        if abs(end-start-d) > 2e-5:
            raise ValueError(f"Wrong equipment duration for {key}")
        self.t[key] = self.variable(key, start, ub=self.cfg.horizon-d)
        self.duration[key] = d

    def arc(self, a, b, lag):
        if self.warm[b] < self.warm[a]+lag-2e-5:
            raise ValueError(f"Handoff violates a required timing row: {a} -> {b} ({lag})")
        self.rows[a,b] = max(self.rows.get((a,b), -math.inf), lag)

    def after(self, a, b, delay=0):
        self.arc(a, b, self.duration[a]+delay)

    def chambers(self):
        # Substitute the selected cycles/first/last/front flags in Integrated.chambers.
        for (ch,q), c in self.cycles.items():
            pfront = c["front"]
            pback, = set(c["pairs"]) - {pfront}
            expose = _exposure_key(c)
            rb = f"rot_before_{ch}_{q}"
            ra = f"rot_after_{ch}_{q}"
            previous = self.cycles.get((ch,q-1))
            following = self.cycles.get((ch,q+1))
            carry_in = set(c["pairs"]) & set(previous["pairs"]) if previous else set()
            carry_out = set(c["pairs"]) & set(following["pairs"]) if following else set()
            self.after(rb, f"load_{pfront}")
            self.after(f"load_{pfront}", expose)
            self.arc(expose, f"load_{pfront}", -self.duration[f"load_{pfront}"])
            for pair in c["pairs"]:
                self.after(f"load_{pair}", expose)
                self.after(expose, f"unload_{pair}")
            if previous:
                self.after(_exposure_key(previous), expose)
            if carry_in:
                self.after(_exposure_key(previous), rb)
                departing, = set(previous["pairs"])-carry_in
                self.after(rb, f"unload_{departing}")
                self.after(f"unload_{departing}", f"load_{pfront}")
            else:
                self.after(f"load_{pback}", rb)
                if previous:
                    for old in previous["pairs"]:
                        for incoming in c["pairs"]:
                            self.after(f"unload_{old}", f"load_{incoming}")
            if not carry_out:
                self.after(expose, ra)
                self.after(f"unload_{pfront}", ra)
                self.after(ra, f"unload_{pback}")

    def robots(self):
        # Native pairwise separation applies across every station. Taking the
        # latest predecessor at each station leaves a valid relaxation of it.
        for robot in ("ATR","VTR"):
            latest = {}
            ordered = sorted((e for e in self.events.values() if e["robot"]==robot),
                             key=lambda e:(e["start"],e["name"]))
            for e in ordered:
                b = e["name"]
                for location, prev in latest.items():
                    a = prev["name"]
                    can_sync = ("job" in prev and "job" in e and prev["kind"]==e["kind"]
                                and prev["kind"] not in ("al_put","al_pick") and location==e["location"]
                                and self.jobs[prev["job"]]["pair"]==self.jobs[e["job"]]["pair"])
                    if can_sync:
                        z = self.variable("sync_"+str(self.sync),
                                          float(abs(e["start"]-prev["start"])<1e-5),vtype="B")
                        self.sync += 1
                        self.model.addCons(self.t[b]-self.t[a] >= self.duration[a]*(1-z))
                        self.model.addCons(self.t[b]-self.t[a] <= self.cfg.horizon*(1-z))
                    else:
                        self.after(a,b,travel(self.cfg,robot,location,e["location"],e["kind"]))
                latest[e["location"]] = e

    def routes(self):
        cfg = self.cfg
        intervals = defaultdict(list)
        for j in self.jobs.values():
            name,p = j["name"],j["pair"]
            get = lambda step: name+"_"+step
            vp, vd = get("source_pick"), get("destination_put")
            load, unload = f"load_{p}", f"unload_{p}"
            self.after(vp,load,cfg.vtr_travel)
            self.after(unload,vd,cfg.vtr_travel)
            self.arc(load,vp,self.duration[load]-cfg.robot_residency)
            self.arc(vd,unload,self.duration[vd]-cfg.robot_residency)
            intervals[("hand",j["vtr_hand_in"])].append((vp,load,0))
            intervals[("hand",j["vtr_hand_out"])].append((unload,vd,0))
            exposure = sum(self.duration[_exposure_key(c)] for c in self.by_pair[p])
            self.arc(unload,load,-self.duration[load]-exposure-cfg.module_residency)
            if not j["product"]:
                intervals[("identity",j["identity"])].append((vp,vd,0))
                continue
            ap, alput, alpick, up = map(get,("origin_pick","al_put","al_pick","upper_put"))
            low,home = get("lower_pick"),get("origin_put")
            for a,b,lag in ((ap,alput,cfg.atr_travel),(alput,alpick,cfg.alignment),
                            (alpick,up,cfg.atr_travel),(up,vp,cfg.pump),
                            (vd,low,cfg.vent),(low,home,cfg.atr_travel)):
                self.after(a,b,lag)
            for a,b in ((ap,alput),(alpick,up),(low,home)):
                self.arc(b,a,self.duration[b]-cfg.robot_residency)
            for a,b in ((alput,alpick),(up,vp),(vd,low)):
                self.arc(b,a,-self.duration[a]-cfg.module_residency)
            intervals["AL"].append((alput,alpick,0))
            intervals["U"].append((up,vp,cfg.upper_reset))
            intervals["L"].append((vd,low,cfg.lower_reset))
            self.model.addCons(self.t[home]+self.duration[home] <= self.initial_score["cmax"]+1e-6)
        for resource, rows in intervals.items():
            # For the two LL slots choose one legal coloring of the Stage A
            # witness and freeze it for every B threshold on that witness.
            nslots = 2 if resource in ("U","L") else 1
            lanes = [None]*nslots
            for a,b,tail in sorted(rows,key=lambda row:(self.warm[row[0]],row[0])):
                lane = next((i for i,last in enumerate(lanes)
                             if last is None or self.warm[last[0]]+self.duration[last[0]]+last[1]
                             <= self.warm[a]+1e-5),None)
                if lane is None:
                    raise ValueError(f"Handoff cannot allocate resource {resource}, event {a}")
                if resource in ("U","L"):
                    self.slot_assignment[a]=lane
                if lanes[lane] is not None:
                    prev,gap = lanes[lane]
                    self.after(prev,a,gap)
                lanes[lane]=(b,tail)
                if tail:
                    self.model.addCons(self.t[b]+self.duration[b]+tail<=cfg.horizon)

    def add_objective(self):
        m,cfg=self.model,self.cfg
        total = sum(j["product"] for j in self.jobs.values())
        grouped = defaultdict(list)
        for p,cycles in self.by_pair.items():
            count = sum(j["product"] for j in self.jobs.values() if j["pair"]==p)
            if not count:
                continue
            load,unload = f"load_{p}",f"unload_{p}"
            offset = self.duration[load] + sum(self.duration[_exposure_key(c)] for c in cycles)
            observed = self.warm[unload]-self.warm[load]-offset
            grouped[cycles[0]["mode"]].append((self.t[unload]-self.t[load]-offset,observed,count))
        spread = self.variable("range", self.initial_score["residence_range"],ub=cfg.module_residency)
        penalty = self.variable("square_penalty", self.initial_score["square_penalty"],
                                ub=cfg.module_residency**2/2)
        terms=[]
        for mode,items in grouped.items():
            vals=[obs for _,obs,_ in items]
            lo=self.variable("lo_"+mode,min(vals),ub=cfg.module_residency)
            hi=self.variable("hi_"+mode,max(vals),ub=cfg.module_residency)
            m.addCons(spread>=hi-lo)
            for expr,_,count in items:
                m.addCons(lo<=expr)
                m.addCons(hi>=expr)
                terms.append(expr*count)
        m.addCons(spread*spread<=2*penalty)
        for x in range(1,math.ceil(cfg.module_residency)+1):
            m.addCons(penalty>=x*spread-x*x/2)
        self.clean = self.initial_score["clean_deficit"]
        obj=self.scip.quicksum(terms)/total+penalty+self.clean
        self.floor = physical_lower(cfg)+self.clean
        m.addCons(obj>=self.floor)
        m.setObjective(obj,"minimize")

    def solve(self, tau, seconds):
        m=self.model
        sol=m.createSol()
        for v in m.getVars(transformed=False):
            m.setSolVal(sol,v,self.warm[v.name])
        if not m.checkSol(sol,completely=True,original=True) or not m.addSol(sol):
            raise ValueError("Active-event model rejected verified handoff clocks")
        m.setRealParam("limits/gap",tau)
        m.setRealParam("limits/time",max(.01,seconds))
        m.optimize()
        raw=m.getDualbound()
        lower=max(self.floor,raw) if math.isfinite(raw) else self.floor
        selected=self.initial
        rejected=[]
        for sol in m.getSols():
            try:
                clocks={n:m.getSolVal(sol,v) for n,v in self.t.items()}
                candidate=_clocked_schedule(self.initial,clocks)
                score=metrics(candidate)
                if score["cmax"]>self.initial_score["cmax"]+3e-5:
                    raise ValueError("Selected point exceeds the handoff cap")
                if score["secondary"]<=self.initial_score["secondary"]+1e-6:
                    selected=candidate
                    break
            except (ValueError,KeyError) as exc:
                rejected.append(str(exc))
        upper=metrics(selected)["secondary"]
        if lower>upper+1e-4:
            raise ValueError(f"Invalid bound pair {lower} > {upper}")
        lower=min(lower,upper)
        gap=(upper-lower)/lower if lower>0 else (0. if upper<=1e-7 else None)
        return selected,dict(method="active-event fixed-handoff projection with free synchronization",
                             stop_reason=str(m.getStatus()),lower=lower,upper=upper,gap=gap,
                             threshold_met=gap is not None and gap<=tau+1e-7, requested_gap=tau,
                             native_dual=raw,native_primal=m.getPrimalbound(),native_nodes=m.getNNodes(),
                             possible_synchronizations=self.sync,solver_seconds=m.getSolvingTime(),
                             physical_replay=selected["validation"],rejected_candidates=rejected,
                             fixed_lock_slot_assignment=self.slot_assignment)


def fixed_secondary(schedule, relative_gap, seconds=90):
    if relative_gap<0 or seconds<=0:
        raise ValueError("Expected a nonnegative gap and positive time budget")
    validation=validate(schedule)
    if not validation["valid"]:
        raise ValueError(f"Stage A handoff failed replay: {validation['errors'][:4]}")
    begin=time.perf_counter()
    projection=_ActiveRetiming(schedule)
    try:
        chosen,record=projection.solve(relative_gap,seconds)
    finally:
        projection.model.freeProb()
    record.update(wall_seconds=time.perf_counter()-begin, cap=metrics(schedule)["cmax"]+1e-6,
                  score=metrics(chosen), full_native_row_replay=False)
    return chosen,record
