"""Resume the three four-wafer RL-DMCT / time-to-target pairs in a foreground console."""
import argparse
import csv
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
FROZEN = HERE.parent / "table4_spbs_300s_20261129"
sys.path.insert(0, str(FROZEN))
import campaign
import prepare

CASE = "n4_h3"
SEEDS = (1, 2, 3)
OUTPUT = JMS / "results" / HERE.name
SOURCE = JMS / "results" / FROZEN.name


def prepare_inputs(official):
    protocol = prepare.read(SOURCE / "protocol.json")
    for name, digest in protocol["worker_sha256"].items():
        if prepare.digest(FROZEN / name) != digest:
            raise ValueError(f"Original worker changed: {name}")
    for seed in SEEDS:
        spec = prepare.prepared_spec(CASE, seed, SOURCE)
        old = prepare.previous.folder_for(CASE, seed, SOURCE)
        new = prepare.previous.folder_for(CASE, seed, OUTPUT)
        for name in ("preparation.json", "schedule.json"):
            prepare.copy_exact(old / name, new / name)
        cert = dict(spec["initial_certificate"], source=(new/"schedule.json").relative_to(JMS).as_posix())
        for name in ("record.json", "assignment.json.gz"):
            relative = Path(cert["record"]).with_name(name)
            prepare.copy_exact(SOURCE/relative, OUTPUT/relative)
        prepare.put_immutable(new/"certificate.json", cert)
        prepare.put_immutable(new/"spec.json", dict(spec, start_schedule=cert["source"],
            preparation=(new/"preparation.json").relative_to(JMS).as_posix(), initial_certificate=cert))
        prepare.prepared_spec(CASE, seed, OUTPUT)
    protocol_record = dict(case=CASE, seeds=list(SEEDS),
        methods=["full", "fa_only"], reference_protocol=prepare.digest(SOURCE/"protocol.json"),
        source_workers=protocol["worker_sha256"], paired_stop="first verified f_A <= same-seed full f_A, or same-seed T_R",
        initialization="identical frozen per-seed SPBS inputs and identical original preparation charge",
        concurrent_pairs=3, scip_threads=1, blas_threads=1)
    if official:
        protocol_record.update(table_stop="Independent unchanged registered fa_only worker, with the same fresh per-seed reference",
            policy_sources={name: prepare.digest(JMS.parent/name) for name in ("pointer_net.py","pointer_net_end_token.py")},
            target_worker_sha256=prepare.digest(HERE/"fa_target.py"))
    prepare.put_immutable(OUTPUT/"protocol.json", protocol_record)


def supervise(official):
    prepare_inputs(official)
    methods = ("full", "fa_only", "table_stop") if official else ("full", "fa_only")
    keys = [(CASE, seed, method) for method in methods for seed in SEEDS]
    with (SOURCE/"by_seed.csv").open(encoding="utf-8-sig", newline="") as stream:
        history = {(int(r["seed"]), r["method"]): r for r in csv.DictReader(stream)
                   if r["case"] == CASE}
    status = OUTPUT/"status.json"
    offset = prepare.read(status)["elapsed_wall_s"] if status.exists() else 0.
    start = time.monotonic()
    env = dict(os.environ)
    for name in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS","BLIS_NUM_THREADS"):
        env[name] = "1"
    active = {}
    while True:
        complete, failed, phases, estimates = [], [], {}, {}
        for key in keys:
            _, seed, method = key
            name = campaign.name(key)
            table_stop = method == "table_stop"
            out = OUTPUT/"table_stop" if table_stop else OUTPUT
            cell_key = (CASE,seed,"fa_only") if table_stop else key
            target = campaign.endpoint(out, cell_key)
            row = history[seed, cell_key[2]]
            estimate = float(row["charged_s"]) - float(row["common_preparation_s"]) if method == "full" else 0.
            if method != "full":
                reference = campaign.endpoint(OUTPUT, (CASE,seed,"full"))
                if not reference.exists():
                    estimates[name] = float(row["charged_s"])-float(row["common_preparation_s"]) if table_stop else (140. if seed == 3 else 3.)
                    continue
                ref = prepare.read(reference)
                spec = prepare.prepared_spec(CASE,seed,OUTPUT)
                estimate = (3. if spec["start_score"]["cmax"] <= ref["f_A"] else
                            min(145., ref["T_R"]-spec["preparation_seconds"]))
                if table_stop:
                    estimate = min(float(row["charged_s"]),ref["T_R"])-spec["preparation_seconds"]
                    if not campaign.endpoint(OUTPUT,(CASE,seed,"fa_only")).exists():
                        estimates[name] = estimate
                        continue
            if target.exists():
                complete.append(name)
                continue
            if name in active and active[name].poll() not in (0,None):
                failed.append(name)
                continue
            launch = OUTPUT/"launches"/(name+".json")
            record = prepare.read(launch) if launch.exists() else {}
            if campaign.process_for(record) is None:
                if name in active:
                    failed.append(name)
                    continue
                script = FROZEN/"full_worker.py" if method == "full" else HERE/"fa_target.py"
                args = ["--case",CASE,"--seed",str(seed)] if method == "full" else ["--seed",str(seed)]
                if table_stop:
                    from verify_table_stop import prepare_seed
                    prepare_seed(OUTPUT, seed)
                    script, args = FROZEN/"controls.py", [CASE,str(seed),"fa_only"]
                with_log = OUTPUT/"launches"/(name+".log")
                with_log.parent.mkdir(parents=True,exist_ok=True)
                with with_log.open("ab") as log:
                    p = subprocess.Popen([sys.executable, "-B","-u","-X","utf8",str(script),*args,
                                          "--output",str(out)], env=env, stdout=log, stderr=log)
                active[name] = p
                record = dict(pid=p.pid, created=psutil.Process(p.pid).create_time())
                prepare.store(launch, record)
            state = OUTPUT/"references"/f"{CASE}__s{seed}"/CASE/"case.json"
            phases[name] = prepare.read(state)["stage"] if method == "full" and state.exists() else method
            spent = time.time()-record["created"]
            if spent < estimate:
                estimates[name] = max(5., estimate-spent)
            elif method == "full":
                estimates[name] = 30.
            else:
                estimates[name] = max(5., ref["T_R"]-spec["preparation_seconds"]-spent)
        left = max((sum(estimates.get(campaign.name((CASE,s,m)),0) for m in methods)
                    for s in SEEDS), default=0)
        elapsed = offset + time.monotonic()-start
        state = dict(completed=complete,failed=failed,active=phases,elapsed_wall_s=elapsed,
                     estimated_remaining_s=left, estimated_total_s=elapsed+left,
                     eta_basis="Historical four-wafer runs and initial target matches, three pairs in parallel. An overdue control uses the remaining paired budget. An overdue full stage is reassessed every 30 s.")
        prepare.store(status,state)
        print(f"{len(complete)}/{len(keys)} done | {len(failed)} failed | {phases} | elapsed {elapsed:.0f}s | "
              f"estimated remaining {left:.0f}s, total {elapsed+left:.0f}s",flush=True)
        if failed:
            raise RuntimeError(f"See launches/*.log: {failed}")
        if len(complete) == len(keys):
            return
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--registered-controls", action="store_true",
                        help="Also reproduce the paper's independently stopped fa_only control, paired to the same full run.")
    args = parser.parse_args()
    OUTPUT = args.output.resolve()
    if not OUTPUT.is_relative_to(JMS/"results") or OUTPUT in (SOURCE, prepare.PREVIOUS):
        raise ValueError("A separate output directory under JMS-version/results is required")
    OUTPUT.mkdir(parents=True,exist_ok=True)
    with campaign.controller_lock(OUTPUT/"supervisor.lock") as owner:
        if owner:
            supervise(args.registered_controls)
        else:
            print("The existing foreground supervisor owns this run.")
