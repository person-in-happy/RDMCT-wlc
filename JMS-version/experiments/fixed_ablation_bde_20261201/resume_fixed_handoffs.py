"""Foreground recovery queue for the finished workers with strict-clock warm failures."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
ERROR = b"Active-event model rejected verified handoff clocks"


def read(path):
    return json.loads(path.read_bytes())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base",type=Path,required=True)
    parser.add_argument("--case",required=True)
    parser.add_argument("--seed",type=int,required=True)
    parser.add_argument("--min-free-gib",type=float,default=3.5)
    args=parser.parse_args()
    base=args.base.resolve()
    output=base/"fixed_clock_recovery"
    output.mkdir(exist_ok=True)
    prefix=f"{args.case}__s{args.seed}__"
    cells=[p for p in sorted((base/"cells").glob(prefix+"*"))
           if any(ERROR in f.read_bytes() for f in p.glob("worker_attempt*.log"))]
    clocks={}
    for p in cells:
        h=read(p/"handoff.json")
        clocks[p]=min(3600.,h["start_B_s"]+600.)
    if not cells:
        raise RuntimeError("No matching failed handoffs")
    started=time.monotonic()
    active=None
    failures={}
    log=None
    while True:
        if active and active[1].poll() is not None:
            p,proc=active
            log.close()
            if proc.returncode:
                failures[p.name]=proc.returncode
            active=None
        waiting=[p for p in cells if not (p/"result.json").exists() and p.name not in failures]
        available=psutil.virtual_memory().available/(1024**3)
        if not active and waiting and available >= args.min_free_gib:
            p=waiting[0]
            stamp=time.strftime("%Y%m%d_%H%M%S")
            log=(p/f"timing_recovery_{stamp}.log").open("a",encoding="utf8")
            cmd=[sys.executable,"-B","-u","-X","utf8",str(HERE/"recover_timing.py"),"--base",str(base),
                 "--case",args.case,"--seed",str(args.seed),"--arm",p.name.split("__")[-1]]
            active=(p,subprocess.Popen(cmd,stdout=log,stderr=subprocess.STDOUT))
        left=0.
        for p in waiting:
            clock=read(p/"clock.json")
            elapsed=clock["used_s"]+(max(0.,time.time()-clock["stamp"]) if clock["active"] else 0.)
            left+=max(0.,clocks[p]-elapsed)
        used=time.monotonic()-started
        status=dict(completed=len(cells)-len(waiting)-len(failures),total=len(cells),failed=failures,
                    active=active[0].name if active else None,elapsed_s=used,remaining_s=left,total_estimate_s=used+left,
                    available_gib=available,minimum_free_gib=args.min_free_gib,waiting_for_memory=not active and bool(waiting),
                    basis="One recovery worker. Sum of remaining inherited phase-B budgets, excluding unbounded waiting for RAM. Early proof can finish sooner.")
        path=output/(prefix.rstrip("_")+".json")
        part=path.with_suffix(".tmp")
        part.write_text(json.dumps(status,indent=2),encoding="utf8")
        part.replace(path)
        print(f"{status['completed']}/{len(cells)} complete, {len(failures)} failed, active {status['active']}, elapsed {used:.0f}s, expected total ~{used+left:.0f}s, remaining ~{left:.0f}s, free {available:.1f} GiB",flush=True)
        if not waiting and not active:
            if failures:
                raise RuntimeError(str(failures))
            return
        time.sleep(5.)


if __name__=="__main__":
    main()
