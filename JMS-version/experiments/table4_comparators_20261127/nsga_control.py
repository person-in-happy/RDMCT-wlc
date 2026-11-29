"""NSGA-II on event-decoded wafer schedules with both legal terminal unload orders."""
from collections import OrderedDict, defaultdict
import gzip
import json
from pathlib import Path
import random
import sys
import time
import uuid
import warnings

import numpy as np
from scipy.optimize import linprog, OptimizeWarning
from scipy.sparse import coo_matrix, vstack

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path[:0] = [str(HERE.parent / "pareto_rl_dmct_20261119"), str(HERE.parent / "lex_campaign_20261127")]
from decoder import Decoder, OrderPattern, Placement, reorder_shared_resources
from evolution import ranks
from common import Config
from timing import BatchTiming
from campaign_audit import audit_schedule

POPULATION = 16
C_WEIGHT = (1., 1., 1., 1., 1., 1., 0.)
B_WEIGHT = (0., .01, .1, 1., 10., 100., 1.)
EPS = 1e-6


class TerminalPattern(OrderPattern):
    def __init__(self, cfg, mode, chamber, members, controls, product_first):
        self.product_first = product_first
        super().__init__(cfg, mode, chamber, members, controls)

    def pair_action(self, p, load):
        last = len(self.members) - 1
        if (self.product_first and not load and p >= last - 1
                and all(w.startswith("D") for w in self.members[last])
                and any(w.startswith("LP") for w in self.members[last - 1])):
            # The inherited pattern issues terminal front unload, rotation,
            # rear unload. Insert the legal first turn and exchange the two exits.
            if p == last:
                self.add("rot_priority", None, f"CH{self.chamber}", last-1, self.cfg.rotation)
                p = last - 1
            else:
                p = last
        return super().pair_action(p, load)


def decode(dec, genome):
    n, cfg = dec.n, dec.cfg
    genes = genome[:5*n]
    flip, clean, merge = (genome[i*n:(i+1)*n] for i in (5, 6, 7))
    blocks = []
    for mode, ch, pairs in dec.pairing(genes):
        lead = dec.index[pairs[0][0]]
        if (mode == "2x2" and merge[lead] and blocks and blocks[-1][:2] == (mode, ch)
                and len(blocks[-1][2]) + len(pairs) <= cfg.cleaning_interval - 1):
            blocks[-1][2].extend(pairs)
        else:
            blocks.append((mode, ch, list(pairs)))
    controls = {w: genes[5*i+2:5*i+4] for i, w in enumerate(dec.labels)}
    patterns = {}
    packing = Placement(cfg, patterns)
    counts = defaultdict(int)
    plan = ()

    def add(mode, ch, pairs, priority=False):
        nonlocal plan
        k = len(plan)
        patterns[k, ch] = TerminalPattern(cfg, mode, ch, pairs, controls, priority)
        plan = packing.place(plan, k, ch)
        return len(patterns[k, ch].cycles)

    for mode, ch, pairs in blocks:
        lead = dec.index[pairs[0][0]]
        cycles = 1 if mode == "4x1" else 1 + len(pairs)
        if counts[ch] + cycles > cfg.cleaning_interval or (counts[ch] and clean[lead] == 1):
            add("clean", ch, [])
            counts[ch] = 0
        counts[ch] += add(mode, ch, pairs, bool(flip[lead]))
    clearance = max(t + max(patterns[k, ch].times) + max(a.duration for a in patterns[k, ch].actions)
                    for k, ch, t in plan)
    for ch in cfg.chambers:
        if counts[ch] == cfg.cleaning_interval:
            add("clean", ch, [])
            k, _, t = plan[-1]
            plan = (*plan[:-1], (k, ch, max(clearance, t)))
            clearance = plan[-1][2] + max(patterns[k, ch].times) + cfg.cleaning_time
    batch = BatchTiming(packing, plan)
    shifts = []
    for pattern, _ in batch.blocks:
        lead = next((w for pair in pattern.members for w in pair if w in dec.index), None)
        shifts.append(-genes[5*dec.index[lead]+4]*cfg.mix_time/2 if lead else 0)
    if any(shifts):
        reorder_shared_resources(batch, shifts)
    return batch


def retime(batch, level, deadline):
    """Convex weighted timing on this genome; update tangents to D²/2 at returned ranges."""
    n = len(batch.actions)
    low = {"4x1": n+3, "2x2": n+4}
    high = {"4x1": n+5, "2x2": n+6}
    makespan, spread, penalty = n, n+1, n+2
    rows, cols, coefs, rhs = [], [], [], []

    def constraint(terms, bound):
        for idx, value in terms:
            rows.append(len(rhs))
            cols.append(idx)
            coefs.append(value)
        rhs.append(bound)

    for i, j, d in sorted(batch.edges):
        constraint(((i, 1), (j, -1)), -d)
    for i in batch.returns:
        constraint(((i, 1), (makespan, -1)), -batch.actions[i].duration)
    objective = np.zeros(n+7)
    population = len(batch.returns)
    for pattern, base in batch.blocks:
        for p, members in enumerate(pattern.members):
            count = sum(w.startswith("LP") for w in members)
            if not count:
                continue
            mode = pattern.mode
            load = base + pattern.handling[p, "pair_load"]
            unload = base + pattern.handling[p, "pair_unload"]
            exposed = batch.cfg.full_time if mode == "4x1" else 2*batch.cfg.mix_time
            d = exposed + batch.actions[load].duration
            # R = unload_start - load_start - handling - exposure.
            constraint(((low[mode], 1), (load, 1), (unload, -1)), -d)
            constraint(((high[mode], -1), (unload, 1), (load, -1)), d)
            objective[load] -= B_WEIGHT[level]*count/population
            objective[unload] += B_WEIGHT[level]*count/population
    for mode in low:
        constraint(((high[mode], 1), (low[mode], -1), (spread, -1)), 0.)
    objective[makespan] = C_WEIGHT[level]
    objective[penalty] = B_WEIGHT[level]
    # The actual cleaning deficit is constant within this fixed structure.
    for knot in range(0, batch.cfg.module_residency + 1, 5):
        constraint(((spread, knot), (penalty, -1)), knot*knot/2)
    matrix = coo_matrix((coefs, (rows, cols)), shape=(len(rhs), n+7)).tocsr()
    bounds = [(0, batch.cfg.horizon-tail) for tail in batch.tails] + [
        (0, batch.cfg.horizon), (0, batch.cfg.module_residency), (0, None)
    ] + [(0, batch.cfg.module_residency)]*4
    result = None
    end = min(deadline, time.monotonic()+2.)
    for _ in range(12):
        remaining = end-time.monotonic()
        if remaining <= .005:
            break
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", category=OptimizeWarning, message="Unrecognized options.*")
            solved = linprog(objective, A_ub=matrix, b_ub=rhs, bounds=bounds, method="highs",
                             options={"threads": 1, "time_limit": remaining,
                                      "primal_feasibility_tolerance": 1e-8,
                                      "dual_feasibility_tolerance": 1e-8})
        if not solved.success:
            break
        result = solved.x
        width = result[spread]
        if not B_WEIGHT[level] or width**2/2 - result[penalty] < 1e-6:
            break
        tangent = np.zeros(n+7)
        tangent[spread], tangent[penalty] = width, -1
        matrix = vstack((matrix, tangent), format="csr")
        rhs.append(width**2/2)
    if result is None:
        return None
    return batch.schedule(result[:n].tolist())


def seed_genome(spec, dec):
    prepared = json.loads((JMS / spec["preparation"]).read_bytes())
    layout = prepared["selected"]
    n = dec.n
    choices = {"by_recipe": lambda i: int(i >= n//2),
               "alternate_pairs": lambda i: i//2 % 2, "one_chamber": lambda i: 0}
    return tuple(v for i in range(n) for v in (0, choices[layout](i), 0, 0, 0)) + (0,)*(3*n+1)


def scored(schedule, case):
    measured = audit_schedule(schedule, case)
    measured["square_penalty"] = measured["residence_range"]**2/2
    return measured, (measured["cmax"], measured["secondary"])


def store_candidate(front, schedule, measures, genome):
    # Use transitive, precision-quantized coordinates for front membership.
    point = tuple(round(measures[k], 7) for k in ("cmax", "secondary"))
    def point_of(item):
        return [round(item["metrics"][k], 7) for k in ("cmax", "secondary")]
    if any(all(x <= y for x, y in zip(point_of(item), point)) for item in front):
        return False
    front[:] = [item for item in front if not all(x <= y for x, y in zip(point, point_of(item)))]
    front.append(dict(metrics=measures, schedule=schedule, genome=genome))
    return True


def run(method, schedule, assignment, spec, deadline, checkpoint=None):
    """Checkpoint carries the full front, scored population, partial generation and RNG state."""
    if method != "nsga2":
        raise ValueError(method)
    seed, case = int(spec["seed"]), spec["key"]
    rng = random.Random(seed)
    dec = Decoder(Config(**spec["config"]))
    base = seed_genome(spec, dec)
    limits = dec.bounds*dec.n + (2,)*dec.n + (4,)*dec.n + (2,)*dec.n + (len(C_WEIGHT),)
    identity = dict(protocol=1, instance=case, seed=seed, input_sha256=spec["input_sha256"])
    cache = OrderedDict()
    if assignment:
        if assignment.get("identity") != identity:
            raise ValueError("NSGA-II checkpoint identity mismatch")
        state = assignment
        a, b, c = state["rng"]
        rng.setstate((a, tuple(b), c))
        cache.update((tuple(g), value) for g, value in state["cache"])
    else:
        metrics, point = scored(schedule, case)
        state = dict(identity=identity, population=[(base, point)], front=[], generation=0,
                     offspring=[], attempted_in_generation=0, evaluated=0, rejected=0,
                     cache_hits=0, priority_observations=0, failure_types={}, seed_pair=point)
        store_candidate(state["front"], schedule, metrics, base)

    def snapshot(reason):
        state["rng"] = rng.getstate()
        state["cache"] = list(cache.items())
        front = state["front"]
        shortest = min(e["metrics"]["cmax"] for e in front)
        winner = min((e for e in front if e["metrics"]["cmax"] <= shortest + EPS),
                     key=lambda e: (e["metrics"]["secondary"], e["metrics"]["cmax"]))
        record = dict(method=method, stage=method, valid=True, stop_reason=reason, metrics=winner["metrics"],
                      population_size=POPULATION, generation=state["generation"], evaluated=state["evaluated"],
                      infeasible_or_undecoded=state["rejected"], failure_types=state["failure_types"],
                      cache_hits=state["cache_hits"], priority_observations=state["priority_observations"],
                      seed=seed, empirical_front=[e["metrics"] for e in front],
                      global_optimality_claim=False, lexicographic_primary_tolerance=EPS,
                      crossover="uniform", mutation_rate=1/len(limits), tournament_size=2)
        return record, winner["schedule"], state

    def finish(reason):
        result = snapshot(reason)
        if spec.get("cell_dir"):
            target = Path(spec["cell_dir"]) / "nsga_front.json.gz"
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
            # A successful controller endpoint is authoritative if the outer wall
            # timer interrupts this export. Each endpoint also carries the archive.
            payload = dict(identity=identity, front=state["front"],
                           point_precision_decimals=7, lexicographic_primary_tolerance=EPS)
            raw = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf8")
            tmp.write_bytes(gzip.compress(raw, compresslevel=3, mtime=0))
            tmp.replace(target)
        return result

    if checkpoint:
        checkpoint(*snapshot("validated_start_or_resume"))
    last_saved = time.monotonic()
    while time.monotonic() < deadline - .02:
        pop = state["population"]
        initializing = len(pop) < POPULATION
        if initializing:
            genome = tuple(rng.randrange(v) for v in limits)
        else:
            rank = ranks(pop)
            def parent():
                i, j = rng.sample(range(POPULATION), 2)
                return pop[min((i, j), key=rank.__getitem__)][0]
            left, right = parent(), parent()
            genome = tuple(rng.randrange(lim) if rng.random() < 1/len(limits) else
                           (x if rng.random() < .5 else y) for x, y, lim in zip(left, right, limits))
        changed = False
        if genome == base:
            point = state["seed_pair"]
        elif genome in cache:
            state["cache_hits"] += 1
            point = cache[genome]
            cache.move_to_end(genome)
        else:
            state["evaluated"] += 1
            point = None
            try:
                candidate = retime(decode(dec, genome), genome[-1], deadline)
            except ValueError as exc:
                # Incompatible resource priorities or Pjob identities are infeasible genotypes.
                msg = str(exc)
                kind = next((s for s in ("Inconsistent event order", "Placement violates",
                                         "Independent D replay failed", "release order",
                                         "Pjob order", "input_first", "input_second", ": pickup ")
                             if s in msg), None)
                if kind is None:
                    raise
                candidate = None
                state["failure_types"][kind] = state["failure_types"].get(kind, 0) + 1
            if time.monotonic() >= deadline:
                break
            if candidate is not None:
                measured, point = scored(candidate, case)
                if time.monotonic() >= deadline:
                    break
                state["priority_observations"] += int(measured["priority_turns"] > 0)
                changed = store_candidate(state["front"], candidate, measured, genome)
            else:
                state["rejected"] += 1
            cache[genome] = point
            if len(cache) > 256:
                cache.popitem(last=False)
        if initializing:
            pop.append((genome, point) if point is not None else (base, state["seed_pair"]))
        else:
            state["attempted_in_generation"] += 1
            if point is not None:
                state["offspring"].append((genome, point))
            if state["attempted_in_generation"] == POPULATION:
                combined = pop + state["offspring"]
                rng.shuffle(combined)
                keys = ranks(combined)
                state["population"] = [combined[i] for i in sorted(range(len(combined)), key=keys.__getitem__)[:POPULATION]]
                state.update(offspring=[], attempted_in_generation=0, generation=state["generation"]+1)
        if checkpoint and (changed or time.monotonic()-last_saved >= 10.):
            checkpoint(*snapshot("verified_front_update" if changed else "population_checkpoint"))
            last_saved = time.monotonic()
        if any(abs(row["metrics"]["cmax"] - spec["lb_A"]) < 1e-7 and
               abs(row["metrics"]["secondary"] - spec["lb_B"]) < 1e-7 for row in state["front"]):
            return finish("common_ideal_point_reached")
    return finish("wall_limit")
