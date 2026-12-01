"""One warm-start comparator. Only discoveries inside the paired wall budget are eligible."""
from pathlib import Path
import gzip
import hashlib
import json
import math
import os
import sys
import time
import uuid

HERE=Path(__file__).resolve().parent
JMS=HERE.parents[1]
SOURCE=JMS/"results/table4_archive_ref_20261128b"
OUT=JMS/"results"/HERE.name
CASES=("n2_h3","n4_h3","n8_h3","n16_h3","n16_h10")
METHODS=("fa_only","fb_only","nsga2","lex_scip")
EPS=1.001e-6

def read(p):
    raw=p.read_bytes()
    return json.loads(gzip.decompress(raw) if p.suffix==".gz" else raw.decode("utf-8-sig"))

def save(p,v):
    p.parent.mkdir(parents=True,exist_ok=True)
    temp=p.with_name(p.name+"."+uuid.uuid4().hex+".tmp")
    raw=json.dumps(v,allow_nan=False,separators=(",",":")).encode()
    temp.write_bytes(gzip.compress(raw,compresslevel=3,mtime=0) if p.suffix==".gz" else raw)
    for i in range(15):
        try:
            os.replace(temp,p)
            return
        except PermissionError:
            if i==14:raise
            time.sleep(.02*(1+i))

def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()

def specification(case,method,seed):
    ref=read(SOURCE/"targets"/f"{case}__s{seed}.json")
    bench=SOURCE/"references"/f"{case}__s{seed}"
    cfg=read(bench/case/"spec.json")
    base=read(SOURCE/"cells"/f"{case}__{method}__s{seed}"/"spec.json")
    assert cfg["input_sha256"]==ref["input_sha256"]==sha(JMS/cfg["start_schedule"])
    assert base["config"]==cfg["config"] and base["seed"]==seed
    assert sha(Path(ref["endpoint"]))==ref["endpoint_sha256"]
    assert cfg["initial_certificate"]["certified"]
    for k in ("method","spbs_seconds","handoff_seconds","budget_seconds"):
        cfg[k]=base[k]
    cfg["reference"]=ref
    return cfg

def worker(case,arm,seed,folder):
    source=specification(case,arm,seed)
    plan=read(folder/"plan.json")
    assert plan["input"]==source["input_sha256"] and plan["program"]==sha(Path(__file__))
    cap=plan["limit"]
    prior=plan["prior"]
    deadline=time.monotonic()+max(0.,plan["until"]-time.time())
    elapsed=lambda: min(cap,prior+max(0.,time.time()-plan["issued"]))
    initial=read(JMS/source["start_schedule"])
    cm,b=source["initial_certificate"]["metrics"]["cmax"],source["initial_certificate"]["metrics"]["secondary"]
    initial_proof=abs(cm-source["lb_A"])<=EPS and abs(b-source["lb_B"])<=EPS
    baseline=dict(metrics=source["initial_certificate"]["metrics"],stage="start",valid=True,method=arm)
    previous=None
    schedule=initial
    assignment=None
    recover=folder/"latest.json"
    if recover.exists():
        last=read(recover);previous=last["record"]
        if last.get("data"):
            schedule=read(folder/last["data"])
        if last.get("assignment"):
            assignment=read(folder/last["assignment"])
        if previous.get("stage")=="start":previous=None
    initial_return=previous or baseline
    proof=initial_proof and arm!="nsga2"
    if proof:
        rec=dict(initial_return,stop_reason="both_bounds_at_shared_initial",certified_global=True)
    elif time.time()>=plan["until"]:
        rec=dict(initial_return,stop_reason="wall_cap_during_startup")
    else:
        from unittest.mock import patch
        sys.path.insert(0,str(HERE.parent/"target_matched_20261127"))
        import target_methods as methods
        import target_native as native
        source.update(resume_record=previous,elapsed_seconds=elapsed(),budget_seconds=cap)
        if time.monotonic()>=deadline:
            rec=dict(initial_return,stop_reason="wall_cap_during_import")
        else:
            class EqualMonitor(methods.Monitor):
                def possible(self,cmax,secondary=None):return False
            latest=[initial_return,schedule,assignment]
            last_checked=[None,0.,0.]
            activity={"stage":"A" if arm!="fb_only" else "B","a":cm,"b":b,"since":time.monotonic()-elapsed()}
            def publish(rec,doc,vals):
                now=time.monotonic()
                if now>deadline:return
                met=rec["metrics"]
                stage=rec.get("stage")
                a,bnow=met["cmax"],met["secondary"]
                a_phase=stage in ("A","fa_only")
                improved=(a<activity["a"]-EPS if a_phase else
                          bnow<activity["b"]-EPS if arm=="fb_only" else
                          a<activity["a"]-EPS or (abs(a-activity["a"])<=EPS and bnow<activity["b"]-EPS))
                if stage not in (arm,"start") and (improved or (stage!=activity["stage"] and not (stage=="B" and activity["stage"]=="B3"))):
                    activity.update(stage=stage,a=a,b=bnow,since=now)
                latest[:]=[rec,doc,vals]
                sig=(stage,round(a,6),round(bnow,6))
                if sig==last_checked[0] and now-last_checked[1]<10:return
                last_checked[:]=[sig,now,elapsed()]
                save_pointer(folder,rec,doc,vals,initial,elapsed())
            large=case.startswith("n16")
            def run_native_clock(x,observer,end):
                m=x.model
                if observer.track_dual and large:m.setLongintParam("limits/stallnodes",source["stall_nodes"])
                while time.monotonic()<end:
                    horizon=min(end,activity["since"]+source["patience_seconds"]) if large else end
                    left=horizon-time.monotonic()
                    if left<=.001:return
                    m.setRealParam("limits/time",m.getSolvingTime()+left)
                    m.optimize()
                    if observer.error:raise observer.error
                    observer.inspect()
                    if str(m.getStatus())!="timelimit":return
                    if time.monotonic()>=horizon-.005:return
            # When an objective is proved optimal, return its optimum. The former
            # target-hitting protocol enumerated ties solely to reach a different target.
            with patch.object(methods,"Monitor",EqualMonitor),patch.object(native,"optimize_until",run_native_clock),patch.object(native,"sample_optimal_face",lambda method,r,s,a,*unused:(r,s,a)):
                out=methods.run(arm,schedule,assignment,source,deadline,publish)
            rec,doc,vals=out
            if not (rec["metrics"]["cmax"]==latest[0]["metrics"]["cmax"] and rec["metrics"]["secondary"]==latest[0]["metrics"]["secondary"]) and time.monotonic()>deadline:
                rec,doc,vals=latest
            schedule=doc
    if proof and schedule!=initial:raise ValueError("Unexpected schedule at initial proof")
    if schedule!=initial:save(folder/"final_schedule.json.gz",schedule)
    result=dict(case=case,seed=seed,method=arm,program=plan["program"],source_sha256=source["input_sha256"],
                reference_sha256=source["reference"]["endpoint_sha256"],limit_s=cap,charged_s=elapsed(),
                stop=rec.get("stop_reason"),search_stop=rec.get("search_stop_reason"),
                actual_attempt_wall_s=time.time()-plan["issued"],stage=rec.get("stage"),f_A=rec["metrics"]["cmax"],
                f_B=rec["metrics"]["secondary"],start_f_A=cm,start_f_B=b,
                unchanged=schedule==initial,initial_both_bounds=initial_proof,
                evaluated=rec.get("evaluated"),policy_calls=rec.get("policy_calls"),nodes=rec.get("nodes"),
                schedule=(source["start_schedule"] if schedule==initial else str((folder/"final_schedule.json.gz").relative_to(JMS))),
                initial_certificate_sha256=sha(SOURCE/"inputs"/case/"certificate.json"))
    result["schedule_sha256"]=sha(JMS/result["schedule"])
    save(folder/"result.json",result)

def save_pointer(folder,record,doc,assignment,initial,elapsed):
    tag=uuid.uuid4().hex
    data=None
    vals=None
    if doc!=initial:
        data=tag+"/schedule.json.gz"
        save(folder/data,doc)
    if assignment is not None:
        vals=tag+"/assignment.json.gz"
        save(folder/vals,assignment)
    save(folder/"latest.json",dict(record=record,data=data,assignment=vals,elapsed_s=elapsed))

if __name__=="__main__":
    worker(sys.argv[1],sys.argv[2],int(sys.argv[3]),Path(sys.argv[4]))
