"""Certify the common input once, before observing any comparator trajectories."""
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path.insert(0,str(HERE.parent / "table4_comparators_20261127"))
sys.path.insert(0,str(HERE.parent / "manuscript_certified_gaps_20261119"))
from native_audit import verify_cell
from inputs import CASES, case_spec
from design import read, save, sha

OUT = JMS / "results/target_matched_20261127"


def initial_certificate(key, out=OUT):
    spec = case_spec(key)
    p = out / "initials" / key / "certificate.json"
    model = JMS / "experiments/terminal_unload_20261125/extended_model.py"
    if p.is_file():
        recorded = read(p)
        proof = out / recorded["record"]
        if (recorded["input_sha256"] != spec["input_sha256"] or recorded["model_sha256"] != sha(model)
                or sha(proof) != recorded["native_record_sha256"] or not recorded["certified"]):
            raise ValueError(f"Changed common start {key}")
        return recorded
    began = time.monotonic()
    audit = verify_cell(out, key, "common_decoder", 1, JMS/spec["start_schedule"], spec["start_score"], spec=spec)
    proof = read(out/audit["record"])
    from campaign_audit import audit_schedule
    events = audit_schedule(read(JMS/spec["start_schedule"]), key)
    result = dict(case=key, certified=audit["valid"], input_sha256=spec["input_sha256"],
                  model_sha256=sha(model), original_rows=audit["checked_original_rows"],
                  source=spec["start_schedule"], record=audit["record"],
                  native_record_sha256=sha(out/audit["record"]), assignment_sha256=proof["assignment_sha256"],
                  physical_checks=events["physical_checks"], metrics=events, native_audit_seconds=time.monotonic()-began,
                  preparation_seconds=spec["preparation_seconds"])
    save(p,result)
    return result


if __name__ == "__main__":
    for key in CASES:
        rec=initial_certificate(key)
        print(key, rec["original_rows"], rec["physical_checks"], flush=True)
