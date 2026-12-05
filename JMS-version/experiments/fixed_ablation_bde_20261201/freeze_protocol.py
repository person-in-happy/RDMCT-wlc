"""Capture or verify the fixed campaign's code, inputs and CPU policy weights."""
import argparse
import csv
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import time
import zipfile

from campaign import HERE, JMS, OUTPUT, save

REPO = JMS.parent
MANIFEST = OUTPUT / "protocol_sources.json"
SNAPSHOT = OUTPUT / "protocol_sources.zip"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def inventory():
    import worker, native_primary, large_primary   # Import the workers' actual dependency paths.
    sys.path.insert(0, str(JMS/"experiments/component_gap_restore_20261119"))
    import component
    sys.path.insert(0, str(REPO/"cie/code"))
    import run_cie_benchmarks
    files = set()
    for module in list(sys.modules.values()):
        name = getattr(module,"__file__",None)
        if name:
            path = Path(name).resolve()
            if path.suffix == ".py" and path.is_file() and path.is_relative_to(REPO) and ".solver_env" not in path.parts:
                files.add(path)
    for name in ("campaign.py","worker.py","trial.py","native_primary.py","large_primary.py","b3_inputs.py",
                 "resume.ps1","prepare_b3.ps1","resume_b3.ps1","run_b3.py"):
        files.add(HERE/name)
    for dirname in ("table2_large_20261201","scale75_repack_20261118","pareto_rl_dmct_20261119",
                    "square_residence_20261125","manuscript_cases_20261119"):
        files.update((JMS/"experiments"/dirname).glob("*.py"))
    archive = JMS/"results/review_d_cuts_20261105_r1/campaign.json"
    files.update(REPO/path for path in json.loads(archive.read_bytes())["assets"])
    policies = REPO/"cie/results/repro_manifest/selected_checkpoint_manifest.csv"
    with policies.open(encoding="utf-8-sig",newline="") as f:
        for row in csv.DictReader(f):
            if row["training_seed"]=="1" and row["family"] in ("hem","proposed"):
                for field in ("checkpoint","variant"):
                    path = REPO/row[field]
                    if sha(path.read_bytes())!=row[field+"_sha256"]:
                        raise ValueError(f"Changed training asset: {path}")
                    files.add(path)
    table=JMS/"results/table2_42_20261201/threshold_cells.csv"
    files.update((table,policies))
    with table.open(encoding="utf-8-sig",newline="") as f:
        for row in csv.DictReader(f):
            if row["selected"] == "True" and row["id"] in ("B3","B6","D6","E6"):
                files.update([JMS/row["schedule_path"],JMS/row["evidence"]])
    for path in (JMS/"results/four_gap_ablation_20261123/inputs").glob("s*/*/*"):
        if path.name in ("schedule.json","assignment.json.gz","primary.json"):
            files.add(path)
    return sorted(files)


def freeze():
    if MANIFEST.is_file():
        validate()
        return
    files = inventory()
    parts = {}
    tmp=SNAPSHOT.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED,compresslevel=6) as output:
        for path in files:
            key=path.relative_to(REPO).as_posix()
            content=path.read_bytes()
            parts[key]=sha(content)
            output.writestr(key,content)
    os.replace(tmp,SNAPSHOT)
    version={p:importlib.metadata.version(p) for p in ("torch","numpy","ortools","pyscipopt","psutil")}
    save(MANIFEST,dict(captured_epoch_s=time.time(),budget_s=3600,stage_A_s=3000,stage_B_s=600,
                       execution="CPU single thread, PYTHONHASHSEED=0, CUDA_VISIBLE_DEVICES empty",
                       snapshot=SNAPSHOT.name,snapshot_sha256=sha(SNAPSHOT.read_bytes()),
                       software_versions=version,files=parts))
    print(f"Captured {len(parts)} files.")


def validate():
    manifest=json.loads(MANIFEST.read_bytes())
    errors=[name for name,wanted in manifest["files"].items() if sha((REPO/name).read_bytes())!=wanted]
    if sha(SNAPSHOT.read_bytes())!=manifest["snapshot_sha256"]:
        errors.append(SNAPSHOT.name)
    if errors:
        raise RuntimeError(f"Frozen execution asset changed: {errors}")
    return len(manifest["files"])


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--verify",action="store_true")
    a=p.parse_args()
    print(f"Verified {validate()} frozen assets." if a.verify else "")
    if not a.verify:
        freeze()
