"""Independent physical replay and handoff checks for the Table 2 large batches."""
from collections import defaultdict
from dataclasses import asdict, is_dataclass
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
BACKEND = JMS / "model4_pjob_nonprocessing_20261103"
SCORE = HERE.parent / "square_residence_20261125" / "score.py"
TOL = 2e-4


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))
_replay = _load_module("table2_original_physical_replay", BACKEND / "validate.py").validate
_score = _load_module("table2_quadratic_score", SCORE).metrics


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _front_first(schedule):
    unload = {e["pair"]: e for e in schedule["events"] if e["kind"] == "pair_unload"}
    checks = 0
    for chamber in schedule["config"]["chambers"]:
        cycles = sorted((c for c in schedule["cycles"] if c["chamber"] == chamber), key=lambda c: c["index"])
        for idx, cycle in enumerate(cycles):
            pairs = set(cycle["pairs"])
            if idx + 1 < len(cycles) and pairs.intersection(cycles[idx + 1]["pairs"]):
                continue
            front = cycle["front"]
            rear, = pairs - {front}
            _require(unload[front]["end"] <= unload[rear]["start"] + TOL,
                     f"Wrong empty-boundary unload order for CH{chamber}, cycle {idx}")
            checks += 1
    return checks


def audit_schedule(schedule, expected_cfg):
    """Accept an exported schedule only after checking its configuration, events and physical score."""
    cfg = asdict(expected_cfg) if is_dataclass(expected_cfg) else expected_cfg
    _require(_json(cfg) == _json(schedule["config"]), "Schedule configuration differs from the frozen instance")
    report = _replay(schedule)
    _require(report["valid"] and report["pjob_release_order_check"], f"Invalid schedule: {report['errors'][:8]}")
    front = _front_first(schedule)
    values = _score(schedule)
    _require(all(math.isfinite(n) for n in values.values()), "Nonfinite physical objective")
    _require(abs(values["cmax"] - schedule["cmax"]) <= TOL, "Reported makespan differs from product return")

    # Derive timings from actual robot actions a second time, independently of the
    # stored wafer fields used in score.py. A shared pair may hold one or two products.
    processing = defaultdict(float)
    for cycle in schedule["cycles"]:
        for pair in cycle["pairs"]:
            processing[pair] += cycle["end"] - cycle["start"]
    events = {e["name"]: e for e in schedule["events"]}
    recipes = {p["id"]: p["mode"] for p in schedule["pairs"]}
    by_recipe = defaultdict(list)
    return_ends = []
    for job in schedule["jobs"]:
        if not job["product"]:
            continue
        pair = job["pair"]
        residence = events[f"unload_{pair}"]["start"] - events[f"load_{pair}"]["end"] - processing[pair]
        _require(residence >= -TOL, f"Negative chamber residence for {job['identity']}")
        by_recipe[recipes[pair]].append(max(0., residence))
        return_ends.append(events[f"{job['name']}_origin_put"]["end"])
    mean = sum(map(sum, by_recipe.values())) / len(return_ends)
    spread = max(max(times) - min(times) for times in by_recipe.values())
    _require(abs(max(return_ends) - values["cmax"]) <= TOL, "Return-event makespan disagrees")
    _require(abs(mean - values["mean_residence"]) <= TOL, "Event-derived residence mean disagrees")
    _require(abs(spread - values["residence_range"]) <= TOL, "Event-derived residence range disagrees")

    return dict(valid=True, physical_checks=report["checks"], front_first_boundaries=front,
                products=len(return_ends), last_operation=max(e["end"] for e in schedule["events"] + schedule["cycles"]),
                config_sha256=hashlib.sha256(_json(cfg).encode()).hexdigest(),
                f_A=values["cmax"], f_B=values["secondary"], **values)


def _structure(schedule):
    time_keys = {"start", "end", "loan_start", "loan_end", "load_start", "load_end", "unload_start", "unload_end"}
    structure = {}
    for section, sort_key in (("pairs", lambda p: p["id"]), ("jobs", lambda j: j["name"]),
                              ("cycles", lambda c: (c["chamber"], c["index"])), ("events", lambda e: e["name"])):
        structure[section] = [{k: v for k, v in item.items() if k not in time_keys}
                              for item in sorted(schedule[section], key=sort_key)]
    return structure


def audit_structure(parent, child):
    """Check fixed physical decisions, serial resource order, and the Stage A makespan cap."""
    _require(_json(parent["config"]) == _json(child["config"]), "Handoff and endpoint configurations differ")
    original = _structure(parent)
    changed = _structure(child)
    for section in original:
        _require(original[section] == changed[section], f"Physical {section} decisions changed in fixed-structure search")
    new_start = {e["name"]: e["start"] for e in child["events"]}
    checks = 0
    for robot in ("ATR", "VTR"):
        order = sorted((e for e in parent["events"] if e["robot"] == robot), key=lambda e: e["start"])
        old_group_start = -math.inf
        group_max = preceding_max = -math.inf
        # Actions tied at handoff may desynchronize. Their internal tie ordering
        # is arbitrary, but no action may reverse an inherited strict precedence.
        for event in order:
            if event["start"] > old_group_start + TOL:
                preceding_max = max(preceding_max, group_max)
                old_group_start, group_max = event["start"], -math.inf
            start = new_start[event["name"]]
            _require(start + TOL >= preceding_max, f"Stage B reversed {robot} precedence at {event['name']}")
            group_max = max(group_max, start)
            checks += 1
    _require(child["cmax"] <= parent["cmax"] + TOL, "Stage B violated the inherited product-return cap")
    return dict(valid=True, robot_precedence_checks=checks, handoff_cap_s=parent["cmax"],
                fixed_structure_sha256=hashlib.sha256(_json(original).encode()).hexdigest())
