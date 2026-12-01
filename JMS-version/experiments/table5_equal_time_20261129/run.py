"""Foreground dispatcher; rerun this file to adopt workers and reuse validated endpoints."""
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import psutil
from worker import ARMS, OUT, HERE, JMS, rows, check_archive, read, digest, EPS

def store(path,data):
    temporary=path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data,indent=2)+"\n","utf8")
    for i in range(15):
        try:
            os.replace(temporary,path)
            return
        except PermissionError:
            if i==14:raise
            time.sleep(.1)

def active(arm):
    for p in psutil.process_iter(["cmdline"]):
        try:
            args=p.info["cmdline"] or []
            if str(HERE/"worker.py") in args and arm in args and "--dest" not in args:
                return p
        except (psutil.NoSuchProcess,psutil.AccessDenied):pass
    return None

def elapsed_at(d, base):
    used=base
    if (d/"progress.json").exists():
        state=read(d/"progress.json");used=max(used,state["charged_s"])
        if (d/"clock.json").exists():
            pulse=read(d/"clock.json")
            if pulse["attempt"]==state["attempt"]:used=max(used,pulse["charged_s"])
    return used

def run():
    OUT.mkdir(parents=True,exist_ok=True)
    allrows=[r for r in rows() if r["arm"] in (*ARMS,"full")]
    for r in allrows:check_archive(r)
    reference={int(r["seed"]):float(r["used_s"]) for r in allrows if r["arm"]=="full"}
    seed3={r["arm"]:r for r in allrows if r["seed"]=="3" and r["arm"] in ARMS}
    for r in allrows:
        if r["seed"]!="3":assert abs(float(r["used_s"])-reference[int(r["seed"])])<1e-6
    launched={}
    wall=time.time()
    while True:
        remaining={}
        finished=[]
        fail=[]
        for arm,r in seed3.items():
            d=OUT/("s3_"+arm);d.mkdir(exist_ok=True)
            result=d/"result.json"
            if result.exists():
                q=read(result)
                assert q["key"]["prior_schedule"]==r["schedule_sha256"] and q["key"]["program"]==digest(HERE/"worker.py")
                assert digest(d/"endpoint/schedule.json")==q["schedule_sha256"]
                assert q["used_s"]<=reference[3]+1e-5
                finished.append(arm);continue
            if active(arm) is None:
                if arm in launched:
                    if launched[arm].poll() is not None and not result.exists():
                        fail.append(arm)
                else:
                    with (d/"worker.log").open("ab") as log:
                        launched[arm]=subprocess.Popen([sys.executable,"-B","-u",str(HERE/"worker.py"),arm],stdout=log,stderr=log)
            remaining[arm]=round(reference[3]-elapsed_at(d,float(r["used_s"])),2)
        spent=round(time.time()-wall,1)
        eta=round(max(remaining.values(),default=0),1)
        status=dict(completed=6+len(finished),total=9,failed=fail,remaining_budget_s=remaining,elapsed_s=spent,
                    estimated_total_s=spent+eta,estimated_remaining_s=eta,
                    basis="Three independent single-thread CPU solvers. Remaining paired solver budgets; setup and validation add wall time.",
                    extended=finished,source="square_residence_20261125/table5/table5_seeds.csv")
        store(OUT/"status.json",status)
        print(f"Table 5: {status['completed']}/9, failed {len(fail)}, wall {spent:.0f}s, ETA {eta:.0f}s, total ~{spent+eta:.0f}s | {remaining}",flush=True)
        if fail:raise RuntimeError(f"See worker.log for {fail}")
        if not remaining:break
        time.sleep(5)
    data=[]
    for r in allrows:
        s,arm=int(r["seed"]),r["arm"]
        q=read(OUT/("s3_"+arm)/"result.json") if s==3 and arm in ARMS else None
        data.append(dict(seed=s,method=arm,f_A=q["f_A"] if q else float(r["f_A"]),f_B=q["f_B"] if q else float(r["f_B"]),
                    old_f_A=float(r["f_A"]),old_f_B=float(r["f_B"]),budget_s=reference[s],used_s=q["used_s"] if q else float(r["used_s"]),
                    additional_s=q["extra_s"] if q else 0,mode=q["stop"] if q else "verified_archive",cut_rounds=q["calls"] if q else r["cut_rounds"],
                    source=(str((OUT/("s3_"+arm)/"result.json").relative_to(JMS)) if q else r["source"])))
    with (OUT/"by_seed.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=data[0]);writer.writeheader();writer.writerows(data)

if __name__=="__main__":
    import msvcrt
    OUT.mkdir(parents=True,exist_ok=True)
    with (OUT/"controller.lock").open("a+b") as lock:
        lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:sys.exit(0)
        run()
