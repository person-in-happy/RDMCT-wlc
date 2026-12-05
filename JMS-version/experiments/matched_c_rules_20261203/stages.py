"""Verified front-first preparation and fixed-handoff secondary search for paired trials."""
import csv
import hashlib
import json
import math
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
RESULTS = JMS / 'results'
sys.path.insert(0, str(HERE.parent / 'fixed_ablation_bde_20261201'))
from trial import audit_schedule, digest, metrics, native, read, rel
from audit_large import audit_structure
from large_endpoints import _ActiveRetiming, _clocked_schedule

GAP = .01
CASES = {
    'D6': ('fixed_ablation_bde_r2_20261201', ('neutral_width4', 'A:common'), ('native_spbs_60', 'A:SPBS')),
    'E6': ('fixed_ablation_bde_20261201', ('e6_beam4', 'A_raw'), ('e6_spbs', 'A_spbs')),
}


def fingerprint(value):
    data = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def case_config(case):
    with (RESULTS / 'table2_42_20261201/threshold_cells.csv').open(encoding='utf-8-sig', newline='') as stream:
        row, = (r for r in csv.DictReader(stream) if r['id'] == case and r['selected'] == 'True')
    cfg = native.Config(**read(JMS / row['schedule_path'])['config'])
    return cfg, float(row['primary_lower'])


def _b6_files(seed, arm):
    kind = 'raw' if arm == 'no_spbs' else 'prepared'
    folder = RESULTS / 'four_gap_ablation_20261123/inputs' / f's{seed}' / kind
    schedule = folder / 'schedule.json'
    values = folder / 'assignment.json.gz'
    certificate = folder / 'primary.json'
    proof = read(certificate)
    protocol = RESULTS / 'table5_one_percent_20261124/protocol.json'
    group = 'no_spbs' if arm == 'no_spbs' else 'full'
    frozen = read(protocol)['inputs'][f'{seed}/{group}']
    if (not proof['replay']['valid'] or digest(schedule) != proof['schedule_sha256']
            or digest(values) != proof['assignment_sha256'] or digest(values) != frozen):
        raise ValueError('B6 original 1% initialization failed its archived certificate')
    return schedule, values, certificate, protocol, proof


def prepare(case, seed, arm):
    """Reuse the original seed-specific initial schedule, charging the archived preparation once."""
    if case not in ('B6', 'D6', 'E6') or seed not in (1, 2, 3):
        raise ValueError(f'Unknown initialization {case} seed {seed}')
    cfg, _ = case_config(case)
    parts, sources = {}, {}
    if case == 'B6':
        path, values, cert, protocol, proof = _b6_files(seed, arm)
        schedule = read(path)
        parts['raw' if arm == 'no_spbs' else 'raw_plus_spbs'] = proof['record']['seconds']
        sources = {rel(p): digest(p) for p in (path, values, cert, protocol)}
    else:
        archive, raw, spbs = CASES[case]
        base = RESULTS / archive
        group = 'no_spbs' if arm == 'no_spbs' else 'full'
        cell = base / 'cells' / f'{case}__s{seed}__{group}'
        trace_path = cell / 'trace.json'
        charges_path = cell / 'preparation_charges.json'
        trace, charges = read(trace_path), read(charges_path)
        sources.update({rel(p): digest(p) for p in (trace_path, charges_path)})
        for name, stage in ((raw,) if group == 'no_spbs' else (raw, spbs)):
            path = base / 'inputs' / case / f's{seed}' / f'{name}.json.gz'
            packed = read(path)
            row, = (r for r in trace if r['stage'] == stage)
            observed = JMS / row['schedule_path']
            schedule = packed['payload']['schedule']
            if (digest(observed) != row['schedule_sha256'] or schedule != read(observed)
                    or packed['charged_s'] != charges[name]):
                raise ValueError(f'{case} seed {seed} {name} disagrees with source trial')
            parts[name] = packed['charged_s']
            sources.update({rel(p): digest(p) for p in (path, observed)})
    audit = audit_schedule(schedule, cfg)
    return schedule, sum(parts.values()), dict(case=case, seed=seed, spbs=arm != 'no_spbs',
        preparation_charges_s=parts, sources=sources, schedule_sha256=fingerprint(schedule),
        config_sha256=audit['config_sha256'], physical_checks=audit['physical_checks'],
        f_A=audit['f_A'], f_B=audit['f_B'])


def assignment(case, seed, arm, schedule, cfg):
    """Return sparse original-model values. B6 has a certified native start for the frozen input."""
    if case == 'B6':
        path, values, *_ = _b6_files(seed, arm)
        if read(path) == schedule:
            return native.quadratic.cell.values(values)
    return native.sparse_witness(cfg, schedule)


class _SecondaryFrontier(native.scip.Eventhdlr):
    """Timestamp feasible clocks and the fixed-projection dual while the budget is open."""
    events = native.scip.SCIP_EVENTTYPE.BESTSOLFOUND | native.scip.SCIP_EVENTTYPE.DUALBOUNDIMPROVED

    def __init__(self, projection, began, limit):
        self.projection, self.began, self.limit = projection, began, limit
        self.lower = projection.floor
        self.upper = projection.initial_score['secondary']
        self.clocks = []

    def eventinit(self):
        self.model.catchEvent(self.events, self)

    def eventexit(self):
        self.model.dropEvent(self.events, self)

    def eventexec(self, event):
        at = time.perf_counter()-self.began
        if at > self.limit:
            return
        bound = self.model.getDualbound()
        if math.isfinite(bound) and abs(bound) < self.model.infinity():
            self.lower = max(self.lower, bound)
        solution = self.model.getBestSol()
        if solution is None:
            return
        upper = self.model.getSolObjVal(solution)
        if upper < self.upper-1e-8:
            clocks = {name:self.model.getSolVal(solution,var) for name,var in self.projection.t.items()}
            self.clocks.append((at, clocks))
            self.upper = upper

    def at_cutoff(self, schedule, cfg, original):
        chosen, audit = schedule, original
        selected_s = 0.
        for at, clocks in reversed(self.clocks):
            try:
                candidate = _clocked_schedule(schedule, clocks)
                candidate_audit = audit_schedule(candidate, cfg)
                audit_structure(schedule, candidate)
                if candidate_audit['f_B'] < original['f_B']:
                    chosen, audit, selected_s = candidate, candidate_audit, at
                    break
            except (ValueError, AssertionError, KeyError):
                continue
        if self.lower > audit['f_B']+1e-4:
            raise ValueError('In-budget fixed-structure dual exceeds the feasible upper bound')
        lower = min(self.lower, audit['f_B'])
        gap = (audit['f_B']-lower)/lower if lower > 0 else (0. if audit['f_B']<=1e-7 else None)
        return chosen, dict(status='total_budget', reached_gap=gap is not None and gap<=GAP+1e-7,
            gap=gap, lower=lower, f_A=audit['f_A'], f_B=audit['f_B'], requested_gap=GAP,
            in_budget=True, charged_s=self.limit, physical_checks=audit['physical_checks'],
            fixed_structure=audit_structure(schedule, chosen), accepted_solution_at_s=selected_s,
            retained_stage_A_handoff=chosen is schedule, in_budget_incumbent_events=len(self.clocks))


def secondary(schedule, *, seed, remaining_s=None):
    """Run once to 1% on the fixed handoff. The full arm has no external wall cutoff."""
    began = time.perf_counter()
    cfg = native.Config(**schedule['config'])
    audit = audit_schedule(schedule, cfg)
    limit = math.inf if remaining_s is None else max(0., float(remaining_s))

    def available():
        return limit - (time.perf_counter() - began)

    def handoff(reason):
        return schedule, dict(status=reason, reached_gap=False, gap=None, lower=None,
            f_A=audit['f_A'], f_B=audit['f_B'], physical_checks=audit['physical_checks'],
            in_budget=True, charged_s=min(limit, time.perf_counter()-began), requested_gap=GAP,
            retained_stage_A_handoff=True, fixed_structure=audit_structure(schedule, schedule))

    if available() <= .01:
        return handoff('total_budget')
    from recover_timing import checked_warm, feasible_clocks, near_integral, repair_warm
    p = _ActiveRetiming(schedule)
    try:
        p.model.setIntParam('randomization/randomseedshift', seed)
        repair = None
        if available() > .01 and not checked_warm(p):
            try:
                _, repair = repair_warm(p, schedule, near_integral(p))
            except (ValueError, KeyError, AssertionError):
                if available() <= .01:
                    return handoff('total_budget')
                _, repair = repair_warm(p, schedule, feasible_clocks(schedule, available()))
        frontier = _SecondaryFrontier(p, began, limit)
        p.model.includeEventhdlr(frontier, 'fixed_clock_frontier', 'Record fixed-structure in-budget endpoints')
        left = available()
        if left <= .01:
            return handoff('total_budget')
        chosen, proof = p.solve(GAP, min(p.model.infinity(), left))
        if available() < 0:
            return frontier.at_cutoff(schedule, cfg, audit)
        accepted = audit_schedule(chosen, cfg)
        structure = audit_structure(schedule, chosen)
        if abs(accepted['f_B']-proof['upper']) > 1e-4:
            raise ValueError('Fixed-structure solver and physical secondary objective disagree')
        return chosen, dict(status=proof['stop_reason'], reached_gap=proof['threshold_met'],
            gap=proof['gap'], lower=proof['lower'], f_A=accepted['f_A'], f_B=accepted['f_B'],
            in_budget=True, charged_s=min(limit, time.perf_counter()-began), requested_gap=GAP,
            physical_checks=accepted['physical_checks'], fixed_structure=structure,
            native_proof=proof, numerical_warm_repair=repair)
    finally:
        p.model.freeProb()
