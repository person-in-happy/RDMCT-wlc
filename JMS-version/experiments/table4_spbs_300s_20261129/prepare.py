"""Register the 15 previously validated SPBS initial schedules for the 300 s run."""
import argparse
import csv
from functools import lru_cache
import hashlib
import importlib.util
import os
from pathlib import Path
import shutil
import uuid

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUTPUT = JMS / "results" / HERE.name
PREVIOUS = JMS / "results/table4_spbs_stall_20261129"
PREVIOUS_CODE = HERE.parent / PREVIOUS.name / "prepare.py"
PROGRAM_HASH = "2a939cc08b74018d499d0ac6c87fec3b9e1a540b1fbedcda805922ba32a7507d"
SUMMARY_HASH = "5bc681fa822e1c4e0bddd04df7753f28cf35439d68ef03dd9e3e3162e9eb1660"

if hashlib.sha256(PREVIOUS_CODE.read_bytes()).hexdigest() != PROGRAM_HASH:
    raise RuntimeError("The previous SPBS input reader no longer matches the registered program")
module_spec = importlib.util.spec_from_file_location("verified_previous_spbs_inputs", PREVIOUS_CODE)
previous = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(previous)
CASES, SEEDS = previous.CASES, previous.SEEDS
read, store, digest = previous.read, previous.store, previous.digest


def prepared_spec(case, seed, output=OUTPUT):
    output = Path(output).resolve()
    spec = previous.prepared_spec(case, seed, output)
    folder = previous.folder_for(case, seed, output)
    if (JMS / spec["start_schedule"] != folder / "schedule.json"
            or JMS / spec["preparation"] != folder / "preparation.json"
            or spec["initial_certificate"] != read(folder / "certificate.json")
            or spec["start_assignment"] is not None or spec["spbs_seconds"] != 0.):
        raise ValueError(f"Unregistered SPBS input for {case} seed {seed}")
    return spec


def copy_exact(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        temporary = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
        shutil.copyfile(source, temporary)
        os.replace(temporary, target)
    if digest(source) != digest(target):
        raise ValueError(f"Input differs from source: {target}")


def put_immutable(path, record):
    if path.exists():
        if read(path) != record:
            raise ValueError(f"Registered file differs: {path}")
    else:
        store(path, record)


@lru_cache(maxsize=None)
def check_source(name, expected):
    if digest(JMS / name) != expected:
        raise ValueError(f"Current source differs from the archived model proof: {name}")


def register(output):
    output = Path(output).resolve()
    if not output.is_relative_to(JMS / "results") or output.is_relative_to(PREVIOUS):
        raise ValueError("Choose a new output directory under JMS-version/results")
    source_index = PREVIOUS / "inputs/summary.csv"
    if digest(source_index) != SUMMARY_HASH:
        raise ValueError("The original 15-row SPBS input index has changed")
    with source_index.open(encoding="utf-8-sig", newline="") as f:
        index = {(row["case"], int(row["seed"])): row for row in csv.DictReader(f)}
    if set(index) != {(case, seed) for case in CASES for seed in SEEDS}:
        raise ValueError("Original input coverage mismatch")
    records = []
    for (case, seed), row in index.items():
        old_dir = previous.folder_for(case, seed, PREVIOUS)
        new_dir = previous.folder_for(case, seed, output)
        spec = previous.prepared_spec(case, seed, PREVIOUS)
        cert = read(old_dir / "certificate.json")
        prep = read(old_dir / "preparation.json")
        native_path = PREVIOUS / cert["record"]
        native = read(native_path)
        base = read(JMS / prep["base"])
        if (spec["initial_certificate"] != cert or spec["config"] != read(old_dir/"schedule.json")["config"]
                or spec["start_schedule"] != row["start_schedule"] or "inputs/" not in spec["start_schedule"]
                or spec["input_sha256"] != row["schedule_sha256"]
                or spec["start_schedule"] != (old_dir/"schedule.json").relative_to(JMS).as_posix()
                or spec["preparation_seconds"] != float(row["matched_preparation_charge_s"])
                or prep["base_seconds"] + prep["spbs_seconds"] != spec["preparation_seconds"]
                or cert["preparation_seconds"] != spec["preparation_seconds"]
                or not prep["fresh_base"] or prep["archive_warm_start"] or spec["start_assignment"] is not None
                or prep["identity"]["seed"] != seed or prep["identity"]["case"] != case
                or digest(JMS / base["start_schedule"]) != prep["identity"]["fresh_base_sha256"]
                or digest(JMS / base["source"]) != prep["identity"]["source_config_sha256"]
                or [entry["level"] for entry in prep["trace"]] != [1,2,3,4,5]
                or not native["full_original_domain"] or not native["valid"]
                or cert["original_rows"] != native["checked_original_rows"]
                or cert["original_rows"] != int(row["original_rows"])
                or native["assignment_sha256"] != cert["assignment_sha256"]
                or spec["start_score"] != cert["metrics"] or prep["start_score"] != spec["start_score"]
                or any(abs(native["native_objectives"][key] - spec["start_score"][key]) > 2e-4
                       for key in ("cmax", "secondary"))):
            raise ValueError(f"Original SPBS lineage, charge or native proof mismatch: {case} seed {seed}")
        for path, expected in {**spec["program_sources"], **native["audit_signature"]["sources"]}.items():
            check_source(path, expected)
        for proof in spec["proof_sources"]:
            check_source(proof["path"], proof["sha256"])
        for name in ("preparation.json", "schedule.json"):
            copy_exact(old_dir/name, new_dir/name)
        for name in ("record.json", "assignment.json.gz"):
            copy_exact(native_path.with_name(name), (output/cert["record"]).with_name(name))
        local_source = (new_dir / "schedule.json").relative_to(JMS).as_posix()
        local_cert = dict(cert, source=local_source)
        local_spec = dict(spec, start_schedule=local_source, initial_certificate=local_cert,
                          preparation=(new_dir/"preparation.json").relative_to(JMS).as_posix())
        put_immutable(new_dir/"certificate.json", local_cert)
        put_immutable(new_dir/"spec.json", local_spec)
        checked = prepared_spec(case, seed, output)
        records.append(dict(case=case, seed=seed, source_input=spec["start_schedule"], start_schedule=local_source,
                            schedule_sha256=checked["input_sha256"], source_spec_sha256=digest(old_dir/"spec.json"),
                            new_spec_sha256=digest(new_dir/"spec.json"), input_preparation_sha256=cert["preparation_sha256"],
                            original_model_sha256=cert["model_sha256"], native_record_sha256=cert["native_record_sha256"],
                            native_assignment_sha256=cert["assignment_sha256"], original_rows=cert["original_rows"],
                            metrics=checked["start_score"], common_preparation_charge_s=checked["preparation_seconds"],
                            base_decoder_s=prep["base_seconds"], spbs_wall_s=prep["spbs_seconds"]))
    identity = dict(inputs=len(records), source_campaign=PREVIOUS.name, source_index_sha256=SUMMARY_HASH,
                    previous_prepare_sha256=PROGRAM_HASH, fresh_spbs_evaluations=0,
                    charged_identically_to_previous=True, rows=records)
    put_immutable(output/"input_identity.json", identity)
    print(f"{len(records)} SPBS input identities, original-model certificates and construction charges verified.", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    register(parser.parse_args().output)
