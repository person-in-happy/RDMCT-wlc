"""Continue the original H=3 pure chained-recipe traces at three prespecified scales."""
import argparse
import math
import msvcrt
from pathlib import Path
import statistics
import subprocess
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
sys.path.insert(0, str(HERE.parent/"table2_h3_large_20261201"))
import run as original

BASE = JMS/"results/table2_h3_large_20261201"
OUT = JMS/"results"/HERE.name
EXTRA = ((560, 100, 10., False), (760, 140, 16., True))*2
RECIPE = "2x2"
read, save, sha, packed = original.read, original.save, original.sha, original.packed


def parent_case(n):
    return BASE/f"n{n}_{RECIPE}"


def contract(sizes, smoke):
    proto = original.contract(False)
    if packed(proto) != packed(read(BASE/"protocol.json")):
        raise ValueError("The baseline source, settings or solver environment has changed")
    files = {p.relative_to(BASE).as_posix(): sha(p.read_bytes()) for n in sizes
             for name in ("case.json","grid.json","config.json","done.json","global_bound.json")
             for p in [parent_case(n)/name]}
    extra = ((560,100,.15,False),) if smoke else EXTRA
    return dict(proto, cases=[(n,RECIPE) for n in sizes],
                baseline_protocol_sha256=sha((BASE/"protocol.json").read_bytes()),
                parent_files_sha256=files, extension_sha256=sha(Path(__file__).read_bytes()),
                sweeps=tuple(original.original.SWEEPS)+extra, baseline_sweeps=2,
                selection="50, 75 and 100 wafers, H=3, pure 2x2; all nine settings per instance",
                recovery="Every window and secondary receipt is committed; interrupted solves restart with remaining time. Completed parent work including the first hits is inherited.",
                smoke=smoke)


def prepare(base, n, proto):
    src = parent_case(n)
    folder = base/src.name
    folder.mkdir(exist_ok=True)
    if (folder/"case.json").exists():
        return
    cfg = read(src/"config.json")
    if not original.check_receipt(src):
        raise ValueError(f"Incomplete original campaign: {src}")
    state = read(src/"case.json")
    if state["input"] != sha(packed([read(BASE/"protocol.json"),cfg])):
        raise ValueError("Stale parent checkpoint")
    keys = {r["schedule"] for r in state["trace"]} | {s["schedule"] for s in state["secondary"].values()}
    for key in keys:
        if original.archive(folder,original.restore(src,key)) != key:
            raise ValueError(f"Changed physical schedule {key}")
    state["input"] = sha(packed([proto,cfg]))
    save(folder/"case.json",state)


def work(base, n, smoke, interrupt):
    proto = read(base/"protocol.json")
    prepare(base,n,proto)
    original.SWEEPS = proto["sweeps"]
    if interrupt:
        assert smoke
        def checkpoint(path,obj):
            save(path,obj)
            if path.name=="case.json" and "sweep2_0" in obj["completed_steps"]:
                raise SystemExit(75)
        original.save = checkpoint
    original.worker(base,n,RECIPE,False)


def estimate(folder,n):
    old = read(parent_case(n)/"case.json")
    # Use same-case original solver times by sweep direction, scaled by window allowance.
    old_times = [max(.12,statistics.mean(r["wall_s"] for k,r in old["window_records"].items()
                                 if k.startswith(f"sweep{i}_")))*4 for i in range(2)]
    st = read(folder/"case.json") if (folder/"case.json").exists() else old
    left = 0.
    for j,(width,_,_,_) in enumerate(EXTRA):
        tag = f"sweep{j+2}"
        total = len(st[tag]) if tag in st else math.ceil(st["trace"][-1]["f_A"]/width)+int(j%2)
        done = [r for k,r in st["window_records"].items() if k.startswith(tag+"_")]
        seconds = statistics.mean(r["wall_s"] for r in done) if len(done)>=3 else old_times[j%2]
        left += max(0,total-len(done))*(seconds+.15)
    sec = [s["detail"].get("solver_seconds",1.) for s in old["secondary"].values()]
    return max(1.,left+3*max(1.,statistics.mean(sec)))


def supervise(base, sizes, smoke):
    base.mkdir(parents=True,exist_ok=True)
    with (base/"controller.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            print("The controller is already running.",flush=True)
            return
        proto = contract(sizes,smoke)
        path = base/"protocol.json"
        if path.exists() and packed(read(path)) != packed(proto):
            raise ValueError("Incompatible experiment checkpoint")
        save(path,proto)
        start=time.monotonic()
        status=base/"status.json"
        carried=read(status)["elapsed_s"] if status.exists() else 0.
        workers={}
        while True:
            done,active,failed,remaining=[],{}, {},[]
            for n in sizes:
                folder=base/parent_case(n).name
                folder.mkdir(exist_ok=True)
                if original.check_receipt(folder):
                    done.append(n)
                    continue
                launch=folder/"launch.json"
                info=read(launch) if launch.exists() else {}
                if not original.live(info):
                    if n in workers and workers[n].poll() not in (0,None):
                        failed[n]=workers[n].returncode
                        continue
                    args=[sys.executable,"-B","-u","-X","utf8",str(Path(__file__)),"--worker",str(n)]
                    if smoke:
                        args.append("--smoke")
                    with (folder/"console.log").open("ab") as log:
                        proc=subprocess.Popen(args,stdout=log,stderr=log)
                    workers[n]=proc
                    save(launch,dict(pid=proc.pid,created=psutil.Process(proc.pid).create_time(),started=time.time()))
                activity=folder/"activity.json"
                active[n]=read(activity)["stage"] if activity.exists() else "initializing"
                remaining.append(estimate(folder,n))
            elapsed=carried+time.monotonic()-start
            eta=max(remaining,default=0.)
            record=dict(completed=len(done),expected=len(sizes),failed=failed,active=active,
                        elapsed_s=elapsed,remaining_s=eta,estimated_total_s=elapsed+eta,
                        concurrency=len(sizes),threads_per_solver=1,estimate_basis="Parallel per-case remaining windows times observed same-pass mean or four times original same-direction mean plus estimated secondary time.")
            save(status,record)
            print(f"{len(done)}/{len(sizes)} | failed {len(failed)} | {active} | elapsed {elapsed:.0f}s | total ~{elapsed+eta:.0f}s | ETA ~{eta:.0f}s",flush=True)
            if failed:
                raise RuntimeError(f"Worker exit codes: {failed}")
            if len(done)==len(sizes):
                break
            time.sleep(3)
        original.validate(base)
        elapsed=carried+time.monotonic()-start
        save(status,dict(record,elapsed_s=elapsed,estimated_total_s=elapsed,verified=True))
        print(f"Verified {len(sizes)*9} final pairs.",flush=True)


if __name__=="__main__":
    args=argparse.ArgumentParser(description=__doc__)
    args.add_argument("--worker",type=int,choices=(50,75,100))
    args.add_argument("--smoke",action="store_true")
    args.add_argument("--interrupt",action="store_true")
    opt=args.parse_args()
    base=OUT/"recovery_test" if opt.smoke else OUT
    sizes=(50,) if opt.smoke else (50,75,100)
    if opt.interrupt:
        if not opt.smoke or opt.worker!=50:
            args.error("Interruption test is limited to the isolated fixture")
        base.mkdir(parents=True,exist_ok=True)
        save(base/"protocol.json",contract(sizes,True))
    if opt.worker:
        work(base,opt.worker,opt.smoke,opt.interrupt)
    else:
        supervise(base,sizes,opt.smoke)
