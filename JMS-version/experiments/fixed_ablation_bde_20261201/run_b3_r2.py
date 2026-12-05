"""Foreground supervisor for the fresh B3 rerun with confirmed native cut dispatch."""
import argparse
import hashlib
from pathlib import Path
import time

import campaign

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OLD = JMS/"results/fixed_cut_b3_20261201"
BASE = JMS/"results/fixed_cut_b3_r2_20261201"
PROOF = JMS/"results/fixed_cut_b3_b6_r2_20261201"/"dispatch_qualification"
WORKER = HERE/"verified_native_worker.py"
METHODS = ("full","hem","scip")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare_inputs():
    stored = {}
    for seed in campaign.SEEDS:
        for role in ("raw","prepared"):
            relative = Path("inputs")/f"s{seed}"/role
            original = OLD/relative
            receipt = campaign.read(original/"verified.json")
            if receipt["original_rows"] < 1:
                raise ValueError("Unverified offline input")
            for name,field in (("assignment.json.gz","assignment_sha256"),("schedule.json.gz","schedule_sha256"),("verified.json",None)):
                source, target = original/name, BASE/relative/name
                expected = receipt[field] if field else sha(source)
                if sha(source)!=expected:
                    raise ValueError(f"Frozen input checksum mismatch: {source}")
                if not target.exists():
                    target.parent.mkdir(parents=True,exist_ok=True)
                    target.write_bytes(source.read_bytes())
                if sha(target)!=expected:
                    raise ValueError(f"Fresh-rerun preparation differs from archived preparation: {target}")
                stored[(relative/name).as_posix()]=expected
    return stored


def registered_inputs():
    inputs=prepare_inputs()
    proof={}
    for label in ("full_blocked","full","hem","scip"):
        path=PROOF/label/"receipt.json"
        r=campaign.read(path)
        if not (r and r["approved"] and r["replicate"]==1 and r["instance"]=="B3"):
            raise ValueError(f"Missing positive/negative B3 dispatch qualification: {path}")
        proof[label]=sha(path)
    files=[HERE/n for n in ("verified_primary.py","verified_native_worker.py","recover_timing.py",
                            "trial.py","worker.py","native_primary.py","campaign.py","run_b3_r2.py","b3_inputs.py")]
    new=dict(case="B3",total_runs=9,methods=list(METHODS),stage_a_s=3000,stage_b_s=600,
             seeds=list(campaign.SEEDS),inputs=inputs,qualification=proof,files={p.name:sha(p) for p in files},
             source=OLD.relative_to(JMS).as_posix(),historical_cells_reused=0)
    path=BASE/"verified_protocol.json"
    if path.exists():
        if new!=campaign.read(path):
            raise ValueError("Registered inputs, qualification, or executable changed")
    else:
        campaign.save(path,new)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-inputs",action="store_true")
    args=parser.parse_args()
    BASE.mkdir(parents=True,exist_ok=True)
    if args.prepare_inputs:
        print(f"{len(prepare_inputs())} previously validated raw/SPBS files copied and rehashed; no old endpoint or clock imported.")
        return
    registered_inputs()
    campaign.CASES=("B3",)
    campaign.SEEDS=(1,2,3)
    campaign.ARMS=METHODS
    campaign.SLOTS=3
    campaign.RESERVE_GIB=3.5
    campaign.PEAK_GIB={"B3":1.6}
    campaign.WORKER=WORKER
    campaign.enable(BASE,campaign.CASES)
    try:
        with campaign.locked(BASE/"controller.lock"):
            campaign.supervise(BASE)
    except BlockingIOError:
        print(f"The verified B3 supervisor remains active. See {BASE/'status.json'}")


if __name__=="__main__":
    main()
