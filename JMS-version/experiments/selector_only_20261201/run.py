"""Foreground runner for the Table 4 single-selector substitution; rerun to resume."""
import argparse
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
BASE = HERE.parent / "table4_spbs_300s_20261129"
sys.path.insert(0, str(BASE))
import campaign
import prepare

OUT = JMS / "results" / HERE.name
SLOTS = 5
BIG_SLOTS = 2
CASES = ("n16_h3", "n8_h3", "n16_h10", "n4_h3", "n2_h3")
KEYS = [(case, seed) for seed in (1,2,3) for case in CASES]


def published(case):
    return JMS / "results" / ("table4_n4_pair_fixed_20261201" if case == "n4_h3" else BASE.name)


def cell_name(key):
    return f"{key[0]}__s{key[1]}"


def prepare_all(output, keys):
    inputs, sources, history = {}, {}, {}
    for case, seed in keys:
        key = case, seed
        name = cell_name(key)
        source = published(case)
        spec = prepare.prepared_spec(case, seed, source)
        old, new = (root / "inputs" / name for root in (source,output))
        for filename in ("preparation.json","schedule.json"):
            prepare.copy_exact(old/filename, new/filename)
        cert = dict(spec["initial_certificate"], source=(new/"schedule.json").relative_to(JMS).as_posix())
        for filename in ("record.json","assignment.json.gz"):
            relative = Path(cert["record"]).with_name(filename)
            prepare.copy_exact(source/relative, output/relative)
        prepare.put_immutable(new/"certificate.json", cert)
        prepare.put_immutable(new/"spec.json",dict(spec, start_schedule=cert["source"],
            initial_certificate=cert, preparation=(new/"preparation.json").relative_to(JMS).as_posix()))
        checked = prepare.prepared_spec(case,seed,output)
        reference = source/"targets"/(name+".json")
        full = prepare.read(reference)
        if (full["input_sha256"] != checked["input_sha256"] or full["preparation_seconds"] != checked["preparation_seconds"]
                or prepare.digest(Path(full["endpoint"]))!=full["endpoint_sha256"]
                or prepare.digest(Path(full["schedule_path"]))!=full["schedule_sha256"]):
            raise ValueError(f"Cannot pair the published reference for {name}")
        inputs[name] = checked["input_sha256"]
        sources[name] = {"file":reference.relative_to(JMS).as_posix(),"sha256":prepare.digest(reference)}
        history[key] = full["preparation_seconds"], full["T_R"]-full["preparation_seconds"]
    frozen = prepare.read(prepare.OUTPUT/"protocol.json")["worker_sha256"]
    if any(prepare.digest(BASE/f)!=h for f,h in frozen.items()):
        raise ValueError("The baseline implementation changed.")
    prepare.put_immutable(output/"protocol.json",dict(
        case_seeds=[cell_name(k) for k in keys], selector="Native SCIP defaults in phase A; no Python selector registered",
        common_search="Full Table 4 A/B1/B2/B3, identical gaps and node/time stagnation, phase caps, SPBS charge and recovery",
        time_limits="Both methods use configuration-specific registered phase and total caps, and independent stagnation stops",
        inputs=inputs, source_targets=sources, baseline_workers=frozen, selector_sha256=prepare.digest(HERE/"selector_worker.py"),
        threads=1, max_concurrent=SLOTS, max_concurrent_16=BIG_SLOTS, device="CPU"))
    return history


def run(output, keys, smoke=False):
    history=prepare_all(output,keys)
    env = os.environ.copy()
    for name in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS","BLIS_NUM_THREADS"):
        env[name]="1"
    status_file=output/"status.json"
    offset=prepare.read(status_file)["elapsed_s"] if status_file.exists() else 0.
    start=time.monotonic()
    handles,done={},{}
    last_write=-30.
    while True:
        active, failed, ready = {},{},[]
        for key in keys:
            if key in done:
                continue
            name=cell_name(key)
            result=output/"targets"/(name+".json")
            if result.exists():
                r=prepare.read(result)
                if (r["input_sha256"] != prepare.read(output/"inputs"/name/"spec.json")["input_sha256"]
                        or r["stall_nodes"]!=100 or r["patience_seconds"]!=300
                        or prepare.digest(Path(r["schedule_path"]))!=r["schedule_sha256"]):
                    raise ValueError(f"Invalid completed endpoint: {result}")
                done[key]=r
                continue
            launch=output/"launches"/name/"process.json"
            issued=prepare.read(launch) if launch.exists() else {}
            if campaign.process_for(issued):
                active[key]=issued
            elif key in handles and handles[key].poll() not in (0,None):
                failed[name]=handles[key].returncode
            else:
                ready.append(key)
        free=psutil.virtual_memory().available/(1024**3)
        for key in ready:
            if failed or len(active)>=SLOTS:
                break
            case,seed=key
            big=case.startswith("n16")
            need=5 if big else 2 if case.startswith("n8") else .8
            if (big and sum(c.startswith("n16") for c,_ in active)>=BIG_SLOTS) or free<need+2.5:
                continue
            folder=output/"launches"/cell_name(key)
            folder.mkdir(parents=True,exist_ok=True)
            cmd=[sys.executable,"-B","-u","-X","utf8",str(HERE/"selector_worker.py"),"--case",case,"--seed",str(seed),"--output",str(output)]
            with (folder/"console.log").open("ab") as log:
                handle=subprocess.Popen(cmd,env=env,stdout=log,stderr=log)
            rec=dict(pid=handle.pid,created=psutil.Process(handle.pid).create_time(),issued=time.time(), command=cmd)
            prepare.store(folder/"process.json",rec)
            active[key],handles[key]=rec,handle
            free-=need
        if time.monotonic()-last_write>=8 or failed or len(done)==len(keys):
            rem,active_report={},{}
            for key in keys:
                if key in done:
                    continue
                case,seed=key
                prep,prior=history[key]
                observed=[v["T_R"]-v["preparation_seconds"] for (c,_),v in done.items() if c==case]
                guess=statistics.median(observed) if observed else prior
                spent=0
                if key in active:
                    folder=output/"references"/cell_name(key)/case
                    state=prepare.read(folder/"case.json") if (folder/"case.json").is_file() else {}
                    spent=max(0,campaign.full_elapsed(output,(case,seed,"full"),prep+time.time()-active[key]["issued"])-prep)
                    active_report[cell_name(key)]=dict(stage=state.get("stage","starting"), search_seconds=round(spent,1))
                rem[key]=max(15,guess-spent) if spent<guess else 60
            eta=max(sum(rem.values())/SLOTS,sum(v for (c,_),v in rem.items() if c.startswith("n16"))/BIG_SLOTS,max(rem.values(),default=0))
            elapsed=offset+time.monotonic()-start
            status=dict(completed=len(done),expected=len(keys),failed=failed,active=active_report,elapsed_s=elapsed,
                        remaining_search_s=eta,estimated_search_total_s=elapsed+eta,estimated_audit_s=0 if smoke else 180,
                        estimate_basis="Same-seed historical full runs; per-case current median after completion. Five slots including at most two 16-wafer runs. Overdue cells reassessed each minute.")
            prepare.store(status_file,status)
            print(f"{len(done)}/{len(keys)} done, {len(failed)} failed | active={active_report} | elapsed {elapsed/60:.1f}m | "
                  f"remaining ~{eta/60:.1f}m, total search ~{(elapsed+eta)/60:.1f}m + validation",flush=True)
            last_write=time.monotonic()
        if failed:
            raise RuntimeError(f"See {output}/launches: {failed}")
        if len(done)==len(keys):
            return
        time.sleep(1)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke",action="store_true")
    args=parser.parse_args()
    out=OUT/"recovery_smoke" if args.smoke else OUT
    with campaign.controller_lock(out/"supervisor.lock") as owner:
        if owner:
            run(out, [("n2_h3",1)] if args.smoke else KEYS, args.smoke)
            if not args.smoke:
                subprocess.run([sys.executable,"-B","-u","-X","utf8",str(HERE/"verify.py")],check=True)
