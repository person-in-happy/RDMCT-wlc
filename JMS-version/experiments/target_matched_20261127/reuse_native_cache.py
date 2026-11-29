"""Reuse original-model certificates for identical physical Table 4 schedules."""
from collections import Counter
import json
import math
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / "table4_comparators_20261127"))
from native_audit import NativeSession, audit_signature, case_spec, verify_cell
from publish import BUDGET, CASES, read, sha, write
from runner import controller_lock

SOURCE = JMS / "results/table4_comparators_20261127"
DESTINATION = JMS / "results/target_matched_20261127"
FILES = ("record.json", "assignment.json.gz")


class CacheOnly(NativeSession):
    def model(self):
        raise ValueError("A matching independently verified original-model certificate is required")


def verify(folder, case, method, seed, schedule, metrics, spec, digest):
    record = read(folder / "native_validation" / digest / "record.json")
    if (record["audit_signature"] != audit_signature() or record["full_original_domain"] is not True
            or record["checked_original_rows"] <= 0 or record["physical_schedule_sha256"] != digest):
        raise ValueError(f"Wrong validation domain, signature, or schedule for {digest}")
    # verify_cell replays the events, canonicalizes the new case, and hashes the assignment.
    proof = verify_cell(folder, case, method, seed, schedule, metrics,
                        spec=spec, session=CacheOnly(spec["config"]))
    if proof["physical_schedule_sha256"] != digest or any(not math.isclose(
            proof["native_objectives"][k], metrics[k], abs_tol=2e-4, rel_tol=0)
            for k in ("cmax", "secondary")):
        raise ValueError(f"Schedule or native objectives differ from the terminal events: {digest}")
    return proof


def install(source, destination):
    if not destination.exists():
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".reuse-") as tmp:
            stage = Path(tmp) / "certificate"
            stage.mkdir()
            for name in FILES:
                shutil.copyfile(source / name, stage / name)
                if sha(source / name) != sha(stage / name):
                    raise IOError(f"Copy verification failed: {stage / name}")
            try:
                stage.rename(destination)
                return True
            except OSError:
                if not destination.is_dir():
                    raise
    # A concurrent native auditor writes the assignment and then commits the record.
    for _ in range(100):
        if all((destination / name).is_file() for name in FILES):
            return False
        time.sleep(.2)
    raise RuntimeError(f"Existing entry is incomplete, retry after the publisher finishes: {destination}")


def run():
    data = DESTINATION / "table4_pooled"
    data.mkdir(parents=True, exist_ok=True)
    with controller_lock(data / "native_cache_reuse.lock") as owner:
        if not owner:
            raise RuntimeError("Another reuse pass is in progress")
        cache = DESTINATION / "native_validation"
        cache.mkdir(exist_ok=True)
        report_path = data / "native_cache_reuse.json"
        origins = read(report_path)["certificates"] if report_path.exists() else {}
        added = Counter()
        seen = set()
        specs = {case: case_spec(case) for case in CASES}
        index = SOURCE / "native_audit.json"
        index_hash = sha(index)
        for row in read(index)["rows"]:
            case, method, seed = row["case"], row["method"], row["seed"]
            digest = row["physical_schedule_sha256"]
            if case not in specs or digest in seen:
                continue
            if not re.fullmatch("[a-f0-9]{64}", digest) or row["record"] != f"native_validation/{digest}/record.json":
                raise ValueError("Unexpected source cache location")
            cell = SOURCE / "cells" / f"{case}__{method}__s{seed}"
            result, old_spec = read(cell / "result.json"), read(cell / "spec.json")
            spec = specs[case]
            if (old_spec["config"] != spec["config"] or
                    (case, method, seed, BUDGET, spec["input_sha256"]) !=
                    tuple(result[key] for key in ("case", "method", "seed", "budget_seconds", "input_sha256"))):
                raise ValueError(f"Historical configuration or inputs differ at {cell}")
            endpoint = (cell / result["endpoint"]).resolve()
            if not endpoint.is_relative_to(cell / "artifacts") or sha(endpoint) != result["endpoint_sha256"]:
                raise ValueError(f"Historical endpoint evidence differs at {cell}")
            meta = read(endpoint)
            schedule = endpoint.with_name("schedule.json.gz")
            if (meta["key"] != cell.name or not meta["record"]["valid"] or meta["record"]["method"] != method
                    or meta["record"]["metrics"] != result["metrics"]
                    or not sha(schedule) == meta["hashes"][schedule.name] == row["source_schedule_sha256"]):
                raise ValueError(f"Historical schedule evidence differs at {cell}")
            args = (case, method, seed, schedule, result["metrics"], spec, digest)
            if verify(SOURCE, *args) != row:
                raise ValueError(f"Historical native audit index differs at {cell}")
            src = SOURCE / "native_validation" / digest
            dst = cache / digest
            imported = install(src, dst)
            verify(DESTINATION, *args)
            seen.add(digest)
            if imported:
                added[case] += 1
            origins[digest] = dict(case=case, source_endpoint=endpoint.relative_to(JMS).as_posix(),
                endpoint_sha256=result["endpoint_sha256"], source_record_sha256=sha(src / FILES[0]),
                destination_record_sha256=sha(dst / FILES[0]), destination_assignment_sha256=sha(dst / FILES[1]),
                imported=imported or origins.get(digest, {}).get("imported", False))
        if sha(index) != index_hash:
            raise RuntimeError("The archival index changed during verification")
        report = dict(source_index=index.relative_to(JMS).as_posix(), source_index_sha256=index_hash,
                      purpose="Publication cache of physical feasibility certificates only",
                      certificates=origins)
        write(report_path, (json.dumps(report, ensure_ascii=False, indent=2)+"\n").encode("utf-8"))
        print(f"Verified {len(seen)} distinct certificates. Imported {sum(added.values())}: {dict(added)}")


if __name__ == "__main__":
    run()
