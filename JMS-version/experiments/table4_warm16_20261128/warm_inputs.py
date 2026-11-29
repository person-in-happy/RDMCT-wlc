"""Prepare and verify the same archived, makespan-first 16-wafer start for every arm."""
import argparse
import math
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
ROOT = JMS / "results/table4_warm16_20261128"
CATALOG = JMS / "results/target_matched_20261127/historical_solutions.json"
CATALOG_SHA = "f0ea95de35bbe95ce1d9a437afe69ff72df2eba4b765741e09e7aa2e2bb4c5cb"
CASES = ("n16_h3", "n16_h10")
sys.path[:0] = [str(HERE.parent / name) for name in
                ("target_matched_20261127", "lex_campaign_20261127", "sublevel_bounds_20261120",
                 "table4_comparators_20261127")]
from inputs import case_spec
from runner import controller_lock, read, save, sha
from campaign_audit import audit_schedule
from historical_solutions import rebuild
from bounds import capacity


def stored_path(path):
    path = path.resolve()
    return path.relative_to(JMS).as_posix() if path.is_relative_to(JMS) else str(path)


def inputs_root(output, key):
    if key not in CASES:
        raise KeyError(key)
    return Path(output).resolve() / "inputs" / key


def prepare(key, output=ROOT):
    from native_audit import NativeSession, verify_cell
    from phases import Config
    output = Path(output).resolve()
    folder = inputs_root(output, key)
    with controller_lock(folder / "preparation.lock") as owner:
        if not owner:
            raise RuntimeError(f"Input preparation already in progress for {key}")
        if (folder / "certificate.json").exists():
            return warm_spec(key, output)
        base = case_spec(key)
        if sha(CATALOG) != CATALOG_SHA:
            raise ValueError("Historical pool differs from the one selected for this comparison")
        # Charge selection, source reading, physical replay, shared schedule creation
        # and safe candidate-bound calculation. Native admission is certified offline.
        started = time.monotonic()
        catalog = read(CATALOG)["cases"][key]
        selected = catalog["best_within_primary_tolerance"]
        schedule = rebuild(selected, key, base["config"])
        score = audit_schedule(schedule, key)
        plan = capacity(Config(**base["config"]), score["cmax"])
        datafile = folder / "schedule.json"
        save(datafile, schedule)
        digest = sha(datafile)
        prep_seconds = time.monotonic() - started
        prep_path = folder / "preparation.json"
        min_b = min(row["f_B"] for row in catalog["feasible"])
        b_first = min((row for row in catalog["feasible"] if row["f_B"] <= min_b + 1e-9),
                      key=lambda row: row["f_A"])
        original_layout = read(JMS / base["preparation"])["selected"]
        prep = dict(case=key, catalog=stored_path(CATALOG), catalog_sha256=CATALOG_SHA,
                    historical_source=selected, secondary_first_historical_source=b_first,
                    start_schedule=stored_path(datafile), input_sha256=digest, start_score=score,
                    capacity=plan, preparation_seconds=prep_seconds, selected=original_layout,
                    selected_layout_use="seed genome for remaining NSGA-II population members",
                    preparation_program_sha256=sha(Path(__file__)))
        save(prep_path, prep)
        began = time.monotonic()
        session = NativeSession(base["config"])
        try:
            checked = verify_cell(output, key, "common_warm_start", 1, datafile, score,
                                  spec=base, session=session)
        finally:
            session.close()
        record_path = output / checked["record"]
        native = read(record_path)
        if (not checked["valid"] or not native["full_original_domain"] or native["checked_original_rows"] <= 0
                or not all(math.isclose(score[k], native["native_objectives"][k], abs_tol=2e-4, rel_tol=0)
                           for k in ("cmax", "secondary"))):
            raise ValueError("The common historical schedule failed full original-model replay")
        model = JMS / "experiments/terminal_unload_20261125/extended_model.py"
        cert = dict(case=key, certified=True, input_sha256=digest, model_sha256=sha(model),
                    original_rows=native["checked_original_rows"], source=stored_path(datafile),
                    record=checked["record"], native_record_sha256=sha(record_path),
                    assignment_sha256=native["assignment_sha256"], physical_checks=score["physical_checks"],
                    metrics=score, native_audit_seconds=time.monotonic()-began, preparation_seconds=prep_seconds,
                    preparation_sha256=sha(prep_path))
        save(folder / "certificate.json", cert)
        return warm_spec(key, output)


def warm_spec(key, output=ROOT):
    """Return immutable input and native proof in the reference and comparator spec format."""
    output = Path(output).resolve()
    folder = inputs_root(output, key)
    prep_path = folder / "preparation.json"
    cert = read(folder / "certificate.json")
    prep = read(prep_path)
    datafile = folder / "schedule.json"
    record = output / cert["record"]
    base = case_spec(key)
    model = JMS / "experiments/terminal_unload_20261125/extended_model.py"
    if (cert["case"] != key or not cert["certified"] or cert["original_rows"] <= 0
            or cert["preparation_sha256"] != sha(prep_path) or cert["native_record_sha256"] != sha(record)
            or cert["assignment_sha256"] != sha(record.with_name("assignment.json.gz"))
            or cert["input_sha256"] != sha(datafile) or cert["input_sha256"] != prep["input_sha256"]
            or cert["model_sha256"] != sha(model) or cert["source"] != stored_path(datafile)
            or cert["metrics"] != prep["start_score"] or cert["preparation_seconds"] != prep["preparation_seconds"]
            or prep["catalog_sha256"] != CATALOG_SHA or prep["preparation_program_sha256"] != sha(Path(__file__))
            or sha(JMS / prep["historical_source"]["schedule"]) != prep["historical_source"]["sha256"]
            or read(datafile)["config"] != base["config"]):
        raise ValueError(f"Changed warm input, original model, or certificate for {key}")
    return dict(base, start_schedule=stored_path(datafile), input_sha256=cert["input_sha256"],
                preparation=stored_path(prep_path), preparation_sha256=sha(prep_path),
                preparation_seconds=prep["preparation_seconds"], capacity=prep["capacity"],
                start_score=prep["start_score"], initial_certificate=cert)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--output", type=Path, default=ROOT)
    args = parser.parse_args()
    for key in args.case or CASES:
        spec = prepare(key, args.output)
        s = spec["start_score"]
        print(f"{key} verified ({s['cmax']:.9f}, {s['secondary']:.9f}), "
              f"{spec['initial_certificate']['original_rows']} original rows; "
              f"shared preparation {spec['preparation_seconds']:.6f} s", flush=True)
