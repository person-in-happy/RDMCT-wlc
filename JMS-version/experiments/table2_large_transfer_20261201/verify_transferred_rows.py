"""Replay the four historical handoffs and six distinct returned schedules against all generated original rows."""
from collections import defaultdict
import gzip
import json
import math
import msvcrt
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[var] = "1"
HERE=Path(__file__).resolve().parent
JMS=HERE.parents[1]
sys.path.insert(0,str(JMS/"tools"))
import verify_table2_large_rows as v

PARENT=JMS/"results/table2_large_transfer_20261201/equal_makespan_orders"
OUT=PARENT.parent/"original_rows"


def lock(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    fp=path.open("a+b")
    fp.seek(0)
    try:
        msvcrt.locking(fp.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        fp.close()
        return None
    return fp


def manifest():
    work={}
    roles=defaultdict(list)
    for r in v.read(PARENT/"summary.json")["endpoints"]:
        folder=PARENT/r["case"]/r["source_sha256"][:16]/"schedules"
        for role in ("parent", "schedule"):
            key=r[role+"_sha256"]
            work[key]=(folder/(key+".json.gz")).relative_to(JMS).as_posix()
            roles[key].append(dict(role=role,source=r["source"],g_B=r["g_B"]))
    return dict(inputs=work,roles=roles,code=v.digest(Path(__file__).read_bytes()),
                original_sources=v.sources(),workers=3,threads=1,
                reference=v.digest((PARENT/"summary.json").read_bytes()),
                config=v.digest((v.BASE/"n75_mixed/config.json").read_bytes()))


def worker(key):
    fp=lock(OUT/"locks"/key[:20])
    if fp is None: # Another controller or surviving child already adopted it.
        return
    proto=v.read(OUT/"protocol.json")
    dst=OUT/"receipts"/(key+".json")
    try:
        if dst.exists():
            return
        t=time.monotonic()
        raw=gzip.decompress((JMS/proto["inputs"][key]).read_bytes())
        if v.digest(raw)!=key:
            raise ValueError("transferred schedule digest mismatch")
        model_config=v.read(v.BASE/"n75_mixed/config.json")
        out,ass=v.check(json.loads(raw),v.Config(**model_config))
        assignment=gzip.compress(v.packed(dict(default=0,nonzero=ass)),compresslevel=3,mtime=0)
        v.write(OUT/"assignments"/(key+".json.gz"),assignment)
        out.update(valid=True,schedule_sha256=key,contract=v.digest(v.packed(proto)),
                   assignment_sha256=v.digest(assignment),elapsed_s=time.monotonic()-t,pid=os.getpid())
        v.write(dst,v.packed(out))
    except Exception as e:
        v.write(OUT/"failures"/(key+".json"),v.packed(dict(error=repr(e),pid=os.getpid())))
        raise
    finally:
        fp.close()


def run():
    ctl=lock(OUT/"run.lock")
    if ctl is None:
        print("Coverage audit is already active. Read original_rows/status.json.",flush=True)
        return
    proto=manifest()
    stamp=v.digest(v.packed(proto))
    target=OUT/"protocol.json"
    if target.exists() and v.read(target)!=proto:
        raise ValueError("Incompatible prior input set")
    v.write(target,v.packed(proto))
    # Use the matching published instance as the initial timing reference.
    official=[v.read(f) for f in (v.OUT/"receipts").glob("*.json")]
    history=[r["elapsed_s"] for r in official if r["n"]==75 and r["recipe"]=="mixed"]
    historic_seconds=statistics.median(history) if history else 14.1*(75/50)**2
    children={}
    pending=set(proto["inputs"])
    verified={}
    start=time.monotonic()
    last=None
    while True:
        for key in list(pending):
            dst=OUT/"receipts"/(key+".json")
            if not dst.exists():
                continue
            r=v.read(dst)
            if not (r["valid"] and r["contract"]==stamp and r["schedule_sha256"]==key and
                    r["assignment_sha256"]==v.digest((OUT/"assignments"/(key+".json.gz")).read_bytes())):
                raise ValueError("Unverified receipt "+key)
            verified[key]=r
            pending.remove(key)
        active=[]
        failed=[]
        for key in sorted(pending):
            probe=lock(OUT/"locks"/key[:20])
            if probe is None:
                active.append(key)
            else:
                probe.close()
                if (OUT/"failures"/(key+".json")).exists():
                    failed.append(key)
                elif key in children:
                    rc=children[key].poll()
                    if rc is None:
                        active.append(key)
                    elif rc!=0:
                        failed.append(key)
        for key in sorted(pending-set(active)-set(failed)):
            if len(active)>=3:
                break
            args=[sys.executable,"-B","-u","-X","utf8",str(Path(__file__).resolve()),"--key",key]
            children[key]=subprocess.Popen(args)
            active.append(key)
        elapsed=time.monotonic()-start
        per=statistics.median(r["elapsed_s"] for r in verified.values()) if verified else historic_seconds
        eta=math.ceil(len(pending)/3)*per
        status=dict(completed=len(verified),total=len(proto["inputs"]),failed=len(failed),active=active,
                    elapsed_s=elapsed,estimated_remaining_s=eta,estimated_total_s=elapsed+eta,
                    eta_basis="median matching original-row replay time in waves of three; "
                              "using current verified receipts when available")
        v.write(OUT/"status.json",v.packed(status))
        line=(len(verified),len(failed),int(elapsed//10))
        if line!=last:
            print(f"{len(verified)}/{len(proto['inputs'])} verified; failed {len(failed)}; "
                  f"active {len(active)}; elapsed {elapsed:.0f}s; ETA {eta:.0f}s",flush=True)
            last=line
        if failed:
            raise ValueError(f"Original-row replay failures: {failed}")
        if not pending:
            break
        time.sleep(1)
    grouped=defaultdict(dict)
    for r in v.read(PARENT/"summary.json")["endpoints"]:
        b=verified[r["schedule_sha256"]]["original_quadratic"]["f_B"]
        if abs(b-r["f_B"])>1e-4:
            raise ValueError("Original quadratic value disagrees with returned process score")
        grouped[r["source"]][str(r["g_B"])]=b
    reductions={k:vals for k,vals in grouped.items() if vals["0.0001"]<vals["0.1"]-1e-4}
    v.write(OUT/"coverage.json",v.packed(dict(contract=stamp,unique_points=len(verified),threshold_grid=grouped,
            improved_orders=reductions,original_linear_rows=sum(r["original_linear"]["rows"] for r in verified.values()),
            original_quadratic_rows=sum(r["original_quadratic"]["rows"] for r in verified.values()),
            replay_seconds=elapsed)))


if __name__=="__main__":
    if len(sys.argv)==3 and sys.argv[1]=="--key":
        worker(sys.argv[2])
    else:
        run()
