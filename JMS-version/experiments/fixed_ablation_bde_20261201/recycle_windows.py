"""Record and recycle the named E6 worker on a completed, durable window boundary."""
import argparse
import hashlib
import json
import msvcrt
from pathlib import Path
import time

import psutil


def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def same_owner(proc, created, folder, arm, seed):
    try:
        args=proc.cmdline()
        return (abs(proc.create_time()-created)<.005 and proc.is_running() and
                any(x.endswith("worker.py") for x in args) and "--ticker" not in args and
                args[args.index("--case")+1]=="E6" and args[args.index("--arm")+1]==arm and
                args[args.index("--seed")+1]==seed and Path(args[args.index("--base")+1]).resolve()==folder)
    except (psutil.Error,ValueError):
        return False


def recycle(base, key, min_gib):
    case, seed, arm=key.split("__")
    number=seed[1:]
    if case!="E6":
        raise ValueError("Only E6 window-search processes may be recycled")
    cell=base/"cells"/key
    root=read(base/"workers.json")[key]
    owner=psutil.Process(root["pid"])
    if abs(owner.create_time()-root["birth_s"])>.005:
        raise RuntimeError("Registered worker PID was recycled")
    candidates=[owner,*owner.children(recursive=True)]
    workers=[p for p in candidates if same_owner(p,p.create_time(),base,arm,number)]
    proc=max(workers,key=lambda p:p.memory_info().private)
    born=proc.create_time()
    if proc.memory_info().private < min_gib*2**30:
        return False
    # Ignore transient state writes that merely announce a new sweep before its solve.
    state=cell/"e6_state.json"
    if not state.exists() or (cell/"primary.json").exists():
        return False
    start=read(state)
    stamp=(start["sweep"],start["window"])
    while same_owner(proc,born,base,arm,number):
        time.sleep(.03)
        if (cell/"primary.json").exists() or (cell/"handoff.json").exists():
            return False
        current=read(state)
        if (current["sweep"],current["window"])==stamp:
            continue
        proc.suspend()
        keep=False
        try:
            current=read(state)
            if not same_owner(proc,born,base,arm,number):
                raise RuntimeError("Frozen process identity changed")
            receipts=list((cell/"A_windows").glob("*.json"))
            receipt=max(receipts,key=lambda p:p.stat().st_mtime_ns)
            last=read(receipt)
            trace=read(cell/"trace.json")
            evidence=cell/"planned_recycles"
            evidence.mkdir(exist_ok=True)
            info=dict(key=key,pid=proc.pid,birth_s=born,registered_pid=root["pid"],registered_birth_s=root["birth_s"],
                      supervisor_worker_pid=root["pid"],supervisor_worker_birth_s=root["birth_s"],
                      private_bytes=proc.memory_info().private,
                      rss_bytes=proc.memory_info().rss,recorded_epoch_s=time.time(),
                      state_sha256=checksum(state),sweep=current["sweep"],window=current["window"],
                      last_completed_receipt=receipt.name,receipt_path=str(receipt.resolve()),receipt_sha256=checksum(receipt),
                      window_receipt=receipt.relative_to(Path(__file__).resolve().parents[2]).as_posix(),window_sha256=checksum(receipt),
                      receipt_end_s=last["finished"],last_f_A=current["last_f_A"],
                      retained_incumbent_sha256=trace[-1]["schedule_sha256"],native_tree_granularity="window")
            # Freeze at least all elapsed time up to this boundary, including any
            # new-window assembly in the few milliseconds before suspension.
            clock=read(cell/"clock.json")
            elapsed=clock["used_s"]+max(0.,info["recorded_epoch_s"]-clock["stamp"]) if clock["active"] else clock["used_s"]
            # Quiesce the pulse writer before checkpointing to avoid a delayed write.
            for other in candidates:
                try:
                    args=other.cmdline()
                    if "--ticker" in args and str(cell.resolve()) in args and str(proc.pid) in args:
                        other.kill()
                except psutil.Error:
                    pass
            elapsed=max(elapsed,last["finished"],read(cell/"pulse.json")["used_s"])
            clock.update(used_s=elapsed,active=False,stamp=info["recorded_epoch_s"])
            info["charged_s"]=elapsed
            tmp=cell/"clock.recycle.tmp"
            tmp.write_text(json.dumps(clock),encoding="utf8")
            tmp.replace(cell/"clock.json")
            dest=evidence/f"{proc.pid}.json"
            dest.write_text(json.dumps(info,indent=2),encoding="utf8")
            proc.kill()
            keep=True
            print(json.dumps(info),flush=True)
            return True
        finally:
            if not keep and proc.is_running():
                proc.resume()
    return False


def watch(base, limit):
    with (base/"e6_memory_guard.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            print("An E6 guard is already active.",flush=True)
            return
        while True:
            status=read(base/"status.json")
            if status["completed"]==status["total"]:
                return
            threshold=min(limit,2.25) if psutil.virtual_memory().available<4*2**30 else limit
            registry=read(base/"workers.json")
            high=[]
            for key,info in registry.items():
                if not key.startswith("E6__"):
                    continue
                cell=base/"cells"/key
                if (cell/"primary.json").exists() or not (cell/"e6_state.json").exists():
                    continue
                _,seed,arm=key.split("__")
                try:
                    root=psutil.Process(info["pid"])
                    if abs(root.create_time()-info["birth_s"])>.005:
                        continue
                    for p in [root,*root.children(recursive=True)]:
                        if same_owner(p,p.create_time(),base,arm,seed[1:]):
                            n=p.memory_info().private
                            if n>=threshold*2**30:
                                high.append((n,key))
                except (psutil.NoSuchProcess,PermissionError):
                    continue
            if high:
                try:
                    recycle(base,max(high)[1],threshold)
                except (KeyError,FileNotFoundError,psutil.NoSuchProcess):
                    pass
            time.sleep(3.)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("base",type=Path)
    p.add_argument("key",nargs="?")
    p.add_argument("--min-gib",type=float,default=3.)
    p.add_argument("--watch",action="store_true")
    a=p.parse_args()
    if a.watch:
        watch(a.base.resolve(),a.min_gib)
    elif a.key:
        recycle(a.base.resolve(),a.key,a.min_gib)
    else:
        p.error("Choose --watch or specify a single E6 cell")
