"""Run or resume 60 isolated comparators with the matching RL-DMCT starts and limits."""
import argparse
import csv
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
import psutil
from worker import HERE,JMS,OUT,SOURCE,CASES,METHODS,read,save,sha,specification

GIB=1024**3

def live(p):
    try:
        process=psutil.Process(p["pid"])
        return process if abs(process.create_time()-p["created"])<.001 and process.is_running() else None
    except (KeyError,psutil.NoSuchProcess):return None

def stop_own(process,folder):
    group=[process]+process.children(recursive=True)
    assert str(folder) in process.cmdline()
    for child in reversed(group):
        try:child.kill()
        except psutil.NoSuchProcess:pass
    psutil.wait_procs(group,timeout=5)

def write_csv(p,data):
    tmp=p.with_suffix(".tmp")
    with tmp.open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=data[0].keys());w.writeheader();w.writerows(data)
    os.replace(tmp,p)

def publish(folder,completed,cells):
    sys.path.insert(0,str(HERE.parent/"target_matched_20261127"))
    import target_methods
    from native_audit import verify_cell
    rows=[]
    for c in cells:
        q=completed[c]
        case,arm,seed=c
        spec=specification(case,arm,seed)
        doc=read(JMS/q["schedule"])
        met=target_methods.audit_schedule(doc,case)
        assert all(abs(a-b)<2e-4 for a,b in ((met["cmax"],q["f_A"]),(met["secondary"],q["f_B"])))
        proof=spec["initial_certificate"]
        if q["unchanged"]:
            assert q["schedule_sha256"]==q["source_sha256"]==proof["input_sha256"]
            # Revalidate the frozen native-row attestation and its archived assignment.
            rec=Path(proof["record"])
            if not rec.is_absolute():rec=SOURCE/rec
            assert sha(rec)==proof["native_record_sha256"]
            assert sha(rec.parent/"assignment.json.gz")==proof["assignment_sha256"]
            validated=proof["original_rows"]
        else:
            validated=verify_cell(folder,case,arm,seed,JMS/q["schedule"],met,spec=spec)["checked_original_rows"]
        rows.append(dict(q,native_rows=validated,physical_checks=met["physical_checks"]))
    write_csv(folder/"by_seed.csv",rows)
    groups=[]
    for case in dict.fromkeys(c[0] for c in cells):
        for method in dict.fromkeys(c[1] for c in cells if c[0]==case):
            rr=[r for r in rows if r["case"]==case and r["method"]==method]
            groups.append(dict(case=case,method=method,n=len(rr),f_A=statistics.mean(r["f_A"] for r in rr),
                               f_B=statistics.mean(r["f_B"] for r in rr),cap_s=statistics.mean(r["limit_s"] for r in rr),
                               charged_s=statistics.mean(r["charged_s"] for r in rr),same_start=sum(r["unchanged"] for r in rr)))
    write_csv(folder/"summary.csv",groups)

def run(out,cap_override=None):
    out.mkdir(exist_ok=True,parents=True)
    cells=[(k,m,s) for s in (1,2,3) for k in CASES for m in METHODS]
    if cap_override is not None:cells=[("n16_h3","nsga2",1)]
    program=sha(HERE/"worker.py")
    dependencies=[HERE.parent/"target_matched_20261127"/f for f in ("target_methods.py","target_native.py","ablation.py")]
    dependencies+=list((HERE.parent/"table4_comparators_20261127").glob("*.py"))
    manifest=dict(worker=program,driver=sha(Path(__file__)),cases=cells,native_threads=1,large_slots=2,small_slots=3,
            frozen={p.relative_to(JMS).as_posix():sha(p) for p in dependencies},
            selectors="CPU, seed 1; SCIP and BLAS single thread",limits="RL-DMCT same-seed actual active wall time; cold worker launch and shared preparation charged; offline checks excluded")
    # Tuples become JSON arrays.
    manifest=json.loads(json.dumps(manifest))
    file=out/"manifest.json"
    if file.exists():assert read(file)==manifest
    else:save(file,manifest)
    env=os.environ.copy()
    env.update({k:"1" for k in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS","BLIS_NUM_THREADS")})
    specs={c:specification(*c) for c in cells}
    folders={c:out/"cells"/f"{c[0]}__{c[1]}__s{c[2]}" for c in cells}
    limits={c:float(cap_override or specs[c]["reference"]["T_R"]) for c in cells}
    previous=read(out/"status.json") if (out/"status.json").exists() else {}
    begin=time.monotonic()
    offset=previous.get("wall_s",0)
    pids={}
    finished={}
    last_update=0.
    while len(finished)<len(cells):
        busy={True:0,False:0}
        active_spent={}
        blocked=[]
        to_launch=[]
        for c in cells:
            if c in finished:continue
            d=folders[c]
            if (d/"result.json").exists():
                q=read(d/"result.json")
                if (q["program"]!=program or q["source_sha256"]!=specs[c]["input_sha256"] or
                   abs(q["limit_s"]-limits[c])>1e-8 or sha(JMS/q["schedule"])!=q["schedule_sha256"]):
                    raise ValueError(f"Inconsistent endpoint {d}")
                finished[c]=q;continue
            big=c[0].startswith("n16")
            f=d/"plan.json"
            state=read(f) if f.exists() else {}
            proc=live(state) if state else None
            if proc:
                busy[big]+=1
                active_spent[c]=min(limits[c],state["prior"]+time.time()-state["issued"])
                if time.time()>state["until"]+70:
                    stop_own(proc,d)
                continue
            prior=specs[c]["preparation_seconds"]
            if state:
                if c in pids:
                    code=pids[c].poll()
                    if code not in (None,0):
                        blocked.append(str(d));continue
                    if code is None:
                        busy[big]+=1;continue
                # A dead worker can resume from its last atomic endpoint and
                # heartbeat. Paused wall time is excluded.
                prior=max(prior,state.get("heartbeat_used_s",state["prior"]))
                if (d/"latest.json").exists():prior=max(prior,read(d/"latest.json")["elapsed_s"])
            to_launch.append((c,big,min(prior,limits[c]),state.get("attempt",0)+1))
        if blocked:
            save(out/"failed.json",blocked)
            raise RuntimeError("Comparator exited unsuccessfully; see worker.log: "+str(blocked))
        for c,big,prior,attempt in to_launch:
            if busy[big]>=(2 if big else 3):continue
            if big and busy[big]>0 and psutil.virtual_memory().available<7*GIB:continue
            d=folders[c];d.mkdir(exist_ok=True,parents=True)
            now=time.time()
            state=dict(program=program,input=specs[c]["input_sha256"],attempt=attempt,prior=prior,
                    issued=now,limit=limits[c],until=now+max(0.,limits[c]-prior))
            save(d/"plan.json",state)
            with (d/"worker.log").open("ab") as log:
                p=subprocess.Popen([sys.executable,"-B","-u",str(HERE/"worker.py"),c[0],c[1],str(c[2]),str(d)],env=env,stdout=log,stderr=log)
            pids[c]=p
            state.update(pid=p.pid,created=psutil.Process(p.pid).create_time());save(d/"plan.json",state)
            active_spent[c]=prior
            busy[big]+=1
        now=time.monotonic()
        if now-last_update>=3 or len(finished)==len(cells):
            for c,used in active_spent.items():
                job=folders[c]/"plan.json";info=read(job);info["heartbeat_used_s"]=used;save(job,info)
            remain={c:max(0.,limits[c]-active_spent.get(c,specs[c]["preparation_seconds"])) for c in cells if c not in finished}
            eta=max(sum(v for c,v in remain.items() if c[0].startswith("n16"))/2,
                    sum(v for c,v in remain.items() if not c[0].startswith("n16"))/3,max(remain.values(),default=0))
            spent=offset+now-begin
            save(out/"status.json",dict(completed=len(finished),total=len(cells),failed=0,active=["/".join(map(str,c)) for c in active_spent],
                    wall_s=round(spent,1),remaining_s=round(eta,1),estimated_total_s=round(spent+eta,1),
                    basis="Matched reference caps, up to 2 large + 3 small CPU workers; may finish earlier on proof or stagnation; validation extra."))
            print(f"Table 4: {len(finished)}/{len(cells)}, failed 0, elapsed {spent:.0f}s, ETA ~{eta:.0f}s, total ~{spent+eta:.0f}s | {busy[True]} large, {busy[False]} small",flush=True)
            last_update=now
        if len(finished)<len(cells):time.sleep(.2)
    publish(out,finished,cells)

if __name__=="__main__":
    import msvcrt
    ap=argparse.ArgumentParser()
    ap.add_argument("--test-dir",type=Path)
    ap.add_argument("--test-seconds",type=float)
    args=ap.parse_args()
    assert bool(args.test_dir)==bool(args.test_seconds)
    dest=args.test_dir or OUT
    dest.mkdir(exist_ok=True,parents=True)
    with (dest/"controller.lock").open("a+b") as lock:
        lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:sys.exit(0)
        run(dest,args.test_seconds)
