"""Foreground reference-gated first-hitting-time comparison. Repeat to resume."""
import argparse
import hashlib
import importlib.util
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import traceback
import uuid

import psutil

HERE = Path(__file__).resolve().parent
from references import CASES, SEEDS, OUTPUT, JMS, ORIGINAL, reference_root, read_reference
from runner import BUDGETS, controller_lock, duration, process_for, read, save, sha, timestamp
from inputs import case_spec
from initials import initial_certificate

OLD = HERE.parent / "table4_comparators_20261127"
SPEC = importlib.util.spec_from_file_location("table4_budget_io", OLD / "campaign.py")
io = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(io)
TABLE4 = ("fa_only", "fb_only", "nsga2", "lex_scip")
TABLE5 = ("no_rerank", "no_spbs", "hem", "scip_default")
GIB = 1024**3
EPS = 1e-6 + 1e-9


def budget_jobs(keys=CASES):
    return [(key, method, seed) for key in keys for seed in SEEDS
            for method in TABLE4 + (TABLE5 if key == "n4_h3" else ())]


def cell_name(cell):
    key, method, seed = cell
    return f"{key}__{method}__s{seed}"


def data_sha(obj):
    import json
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def register(out, lanes, ref_lanes):
    from joint_algorithms import policy_record
    files = [*map(lambda n: HERE/n, ("controller.py","target_methods.py","target_native.py","ablation.py","initials.py","references.py")),
             *map(lambda n: OLD/n, ("single_objective.py","lex_control.py","nsga_control.py","campaign.py","native_audit.py","publish.py"))]
    for kind in ("hem","proposed_no_structure"):
        rec = policy_record(kind, 1)
        files.extend(Path(rec[k]) for k in ("config","checkpoint"))
    files.append(HERE.parent / "pareto_rl_dmct_20261119/evolution.py")
    spec = dict(cells=budget_jobs(), seeds=SEEDS, table4=TABLE4, table5=TABLE5, comparator_lanes=lanes,
                max_new_references=ref_lanes, reference_file=sha(ORIGINAL/"manifest.json"),
                programs={p.resolve().relative_to(JMS.parent).as_posix(): sha(p) for p in files},
                initial_programs=case_spec("n2_h3")["program_sources"], primary_tolerance=EPS,
                stop="first original-row and physical feasible fA <= fA_R + epsilon, or actual reference active wall time",
                cap_ledger="T_R of the completed same case and seed, with shared decoder charge; no 240-second endpoints",
                native_threads=1, native_memory_mib=10000, training_seed=1)
    p=out/"manifest.json"
    if p.exists() and data_sha(spec)!=data_sha(read(p)):
        raise ValueError("Target-matched campaign fingerprint changed")
    save(p,spec)


def worker(folder,token):
    spec=read(folder/"spec.json")
    a=folder/"attempts"/token
    plan=read(a/"plan.json")
    proc=psutil.Process()
    save(a/"identity.json",dict(pid=proc.pid,created=proc.create_time()))
    last=-math.inf
    previous_stage=None
    try:
        sys.path.insert(0,str(HERE))
        from target_methods import run
        if plan["source"]:
            p=folder/plan["source"]
            meta=io.endpoint(folder,plan["source"])
            schedule=read(p.parent/"schedule.json.gz")
            values=read(p.parent/"assignment.json.gz") if "assignment.json.gz" in meta["hashes"] else None
            previous=meta["record"]
        else:
            schedule,values,previous=read(JMS/spec["start_schedule"]),None,None
        elapsed=plan["prior"]+max(0.,time.time()-plan["started"])
        spec.update(elapsed_seconds=elapsed,resume_elapsed_s=elapsed,charged_seconds=elapsed,
                    resume_record=previous,cell_dir=str(folder))
        hard=plan["deadline"]
        limit=float(spec["reference"]["T_R"])

        def checkpoint(record,sched,assignment,force=False):
            nonlocal last,previous_stage
            now=time.monotonic()
            hit=bool(record.get("target_hit"))
            if (not force and not hit and not record.get("cell_finished") and
                    previous_stage==record.get("stage") and now-last<8):
                return
            if hit:
                if (record.get("hit_time_seconds") is None or record["hit_time_seconds"]>limit+1e-8
                        or record["metrics"]["cmax"]>spec["reference"]["fA_R"]+EPS):
                    raise ValueError("Out-of-window or invalid reported first hit")
            elif time.time()>hard and not (force and record.get("stop_reason")=="time_limit"):
                return
            if not record.get("valid") or any(not math.isfinite(record["metrics"][k]) for k in ("cmax","secondary")):
                raise ValueError("Missing verified physical incumbent")
            dest=folder/"artifacts"/uuid.uuid4().hex
            save(dest/"schedule.json.gz",sched)
            names=["schedule.json.gz"]
            if assignment is not None:
                save(dest/"assignment.json.gz",assignment)
                names.append("assignment.json.gz")
            rec=dict(record,method=spec["method"])
            save(dest/"endpoint.json",dict(key=folder.name,record=rec,hashes={n:sha(dest/n) for n in names}))
            relative=(dest/"endpoint.json").relative_to(folder).as_posix()
            save(a/"latest.json",dict(endpoint=relative,at=time.time()))
            if hit and not (a/"hit.json").exists():
                save(a/"hit.json",dict(endpoint=relative,at=time.time()))
            last,previous_stage=now,record.get("stage")

        deadline=time.monotonic()+max(0.,hard-time.time())
        ans=run(spec["method"],schedule,values,spec,deadline,checkpoint)
        checkpoint(*ans,force=True)
        save(a/"exit.json",dict(ok=True,ended=time.time(),algorithm_reason=ans[0]["stop_reason"]))
        return 0
    except Exception:
        err=traceback.format_exc()
        print(err,flush=True)
        save(a/"exit.json",dict(ok=False,detail=err,ended=time.time()))
        return 1


def work_process(args,log=None):
    env=os.environ.copy()
    env.update({k:"1" for k in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS","BLIS_NUM_THREADS")})
    p=subprocess.Popen([sys.executable,"-B","-u","-X","utf8",*map(str,args)],cwd=HERE,env=env,
                       stdout=log,stderr=subprocess.STDOUT if log else None)
    return psutil.Process(p.pid)


def launch(folder,c,reference):
    token=uuid.uuid4().hex
    now=time.time()
    plan=dict(started=now,deadline=now+max(0.,reference["T_R"]-c["spent"]),prior=c["spent"],token=token,source=c["endpoint"])
    a=folder/"attempts"/token
    save(a/"plan.json",plan)
    c.update(active=plan,status="running")
    save(folder/"state.json",c)
    with (a/"worker.log").open("ab") as log:
        p=work_process([Path(__file__).resolve(),"worker",folder,token],log)
    if not (a/"identity.json").exists():
        save(a/"identity.json",dict(pid=p.pid,created=p.create_time()))
    return p


def emit_result(folder,c,ref,reason):
    ptr=c["endpoint"]
    rec=io.endpoint(folder,ptr)["record"]
    spec=read(folder/"spec.json")
    hit=bool(rec.get("target_hit"))
    if rec["metrics"]["cmax"] <= ref["fA_R"]+EPS and not hit:
        raise ValueError(f"A timely qualifying schedule was not registered as a first hit: {folder.name}")
    if hit:
        t=rec["hit_time_seconds"]
        if not (0<=t<=ref["T_R"]+1e-8):
            raise ValueError("Invalid hitting time")
        reason="initial_hit" if rec.get("stop_reason")=="initial_hit" or rec.get("hit_source")=="initial_hit" else "target_hit"
    else:
        t=None
    ident=dict(case=spec["key"],method=spec["method"],seed=spec["seed"])
    res=dict(**ident,reference=ref,fA_R=ref["fA_R"],T_R=ref["T_R"],budget_seconds=ref["T_R"],
             source_endpoint_sha256=ref["endpoint_sha256"],input_sha256=spec["input_sha256"],
             endpoint=ptr,endpoint_sha256=sha(folder/ptr),metrics=rec["metrics"],target_hit=hit,hit_time_seconds=t,
             elapsed_seconds=t if hit else ref["T_R"],evaluation_seconds=t if hit else ref["T_R"],
             actual_elapsed_seconds=c["spent"],natural_exhausted_search_seconds=c.get("exhausted_seconds"),
             stop_reason=reason,censor_at_seconds=None if hit else ref["T_R"])
    save(folder/"result.json",res)
    c.update(status="completed",active=None)
    save(folder/"state.json",c)


def settle(folder,c,reason,ref):
    a=c["active"]
    attempt=folder/"attempts"/a["token"]
    exitdata=read(attempt/"exit.json") if (attempt/"exit.json").exists() else {}
    ended=exitdata.get("ended",time.time())
    charge=max(0.,min(a["deadline"],ended)-a["started"])
    c["spent"]+=charge
    pointer=next((read(attempt/n)["endpoint"] for n in ("hit.json","latest.json") if (attempt/n).exists()),c["endpoint"])
    c.update(active=None,endpoint=pointer)
    save(attempt/"accounting.json",dict(charged=charge,reason=reason,endpoint=pointer))
    rec=io.endpoint(folder,pointer)["record"] if pointer else {}
    if rec.get("target_hit"):
        emit_result(folder,c,ref,"target_hit")
        return
    if reason in ("pause","lost","worker_error"):
        c.update(status="queued")
        if reason!="pause":
            c["retries"]+=1
            if c["retries"]>=2 or c["spent"]>=ref["T_R"]-.1:
                c.update(status="failed",error=exitdata.get("detail",reason))
    elif not rec:
        c.update(status="failed",error="No in-budget, verified schedule checkpoint")
    elif reason=="returned" and exitdata.get("algorithm_reason")=="natural_exhausted" and ref["T_R"]-c["spent"]>.1:
        c.update(status="observing",until=time.time()+ref["T_R"]-c["spent"],exhausted_seconds=c["spent"])
    else:
        emit_result(folder,c,ref,"time_limit")
        return
    save(folder/"state.json",c)


def reference_pids(out):
    found={}
    for proc in psutil.process_iter(["cmdline","name"]):
        args=proc.info.get("cmdline") or []
        if (not any(Path(v).as_posix().lower()==(HERE/"references.py").as_posix().lower() for v in args)
                or "run" not in args or "--case" not in args or "--seed" not in args):
            continue
        configured=Path(args[args.index("--output")+1]) if "--output" in args else OUTPUT
        if configured.resolve()!=out.resolve():
            continue
        found[(args[args.index("--case")+1],int(args[args.index("--seed")+1]))]=proc
    return found


def control(out,lanes=6,ref_lanes=3):
    with controller_lock(out/"controller.lock") as owner:
        if not owner:
            print("Existing foreground supervisor owns the matched campaign.",flush=True)
            return 0
        register(out,lanes,ref_lanes)
        cells=budget_jobs()
        refs={}
        errors={}
        state={}
        handles={}
        prior=read(out/"status.json").get("elapsed_seconds",0.) if (out/"status.json").exists() else 0.
        began=time.monotonic()
        stopped=False
        for cell in cells:
            f=out/"cells"/cell_name(cell)
            if (f/"state.json").exists():
                state[cell]=read(f/"state.json")
                if state[cell]["status"]=="observing" and state[cell].get("until") is None:
                    state[cell]["until"]=time.time()+state[cell]["observation_left"]
                    save(f/"state.json",state[cell])
                if (f/"result.json").exists():
                    result=read(f/"result.json")
                    io.endpoint(f,result["endpoint"])
                    if result["endpoint_sha256"]!=sha(f/result["endpoint"]):
                        raise ValueError(f"Result was altered: {f}")
                    state[cell].update(status="completed",active=None)
        last_report=0.
        last_ref_check=-math.inf
        live_refs={}
        ref_history={}
        while True:
            now=time.time()
            changed=False
            if time.monotonic()-last_ref_check>=5:
                live_refs=reference_pids(out)
                for key in CASES:
                    for seed in SEEDS:
                        iden=key,seed
                        if iden in refs or iden in errors:
                            continue
                        root=reference_root(key,seed,out)
                        file=root/key/"case.json"
                        if not file.is_file():
                            continue
                        s=read(file)
                        ref_history[iden]=s["state"]
                        if s["state"]=="failed":
                            errors[iden]="reference solver failed: "+str(s.get("stages"))[-700:]
                        if s["state"]=="completed":
                            evidence=read_reference(key,seed,output=out)
                            if evidence:
                                refs[iden]=evidence
                                save(out/"targets"/f"{key}__s{seed}.json",evidence)
                                changed=True
                last_ref_check=time.monotonic()
            for cell in cells:
                key,method,seed=cell
                ref=refs.get((key,seed))
                if not ref:
                    continue
                folder=out/"cells"/cell_name(cell)
                if cell not in state:
                    spec=case_spec(key)
                    cert=initial_certificate(key,out)
                    spec.update(method=method,seed=seed,training_seed=1,reference=ref,initial_certificate=cert,
                                budget_seconds=ref["T_R"],handoff_seconds=BUDGETS[key][0],
                                spbs_seconds=60.,memory_mib=10000)
                    save(folder/"spec.json",spec)
                    state[cell]=dict(status="queued",active=None,spent=spec["preparation_seconds"],endpoint=None,retries=0)
                    save(folder/"state.json",state[cell])
                c=state[cell]
                if c["status"]=="observing" and now>=c["until"]:
                    emit_result(folder,c,ref,"time_limit")
                    changed=True
                if not c.get("active"):
                    continue
                a=c["active"]
                att=folder/"attempts"/a["token"]
                p=handles.get(cell) or process_for(folder,a)
                if (att/"exit.json").exists():
                    reason="returned" if read(att/"exit.json")["ok"] else "worker_error"
                elif now>a["deadline"]+12.:
                    io.stop(p)
                    reason="time_limit"
                elif now>a["started"]+12 and (not p or not p.is_running()):
                    reason="lost"
                else:
                    continue
                settle(folder,c,reason,ref)
                handles.pop(cell,None)
                changed=True
            if (out/"pause.request").exists():
                (out/"pause.request").unlink()
                stopped=True
            active=[k for k,c in state.items() if c.get("active")]
            nref=len(live_refs)
            if not stopped:
                # Prefer starting prerequisites early, while reserving slots for released comparisons.
                for key in CASES:
                    for seed in (2,3):
                        iden=key,seed
                        if (nref>=ref_lanes or nref+len(active)>=lanes or iden in refs or iden in live_refs or iden in errors):
                            continue
                        heavy=sum(k[0].startswith("n16_") for k in [*active,*live_refs])
                        if (psutil.virtual_memory().available/GIB < (11.5 if key.startswith("n16_") else 9.)
                                or (key.startswith("n16_") and heavy>=2)):
                            continue
                        rr=reference_root(key,seed,out)
                        rr.mkdir(parents=True,exist_ok=True)
                        with (rr/"foreground.log").open("ab") as log:
                            p=work_process([HERE/"references.py","run","--case",key,"--seed",seed,"--output",out],log)
                        live_refs[iden]=p
                        nref+=1
                        changed=True
                for cell in cells:
                    if len(active)+nref>=lanes:
                        break
                    if cell not in state or state[cell]["status"]!="queued":
                        continue
                    key,method,seed=cell
                    heavy=sum(k[0].startswith("n16_") for k in [*active,*live_refs])
                    if (psutil.virtual_memory().available/GIB < (10.5 if key.startswith("n16_") else 7.5)
                            or (key.startswith("n16_") and heavy>=2)):
                        continue
                    handles[cell]=launch(out/"cells"/cell_name(cell),state[cell],refs[key,seed])
                    active.append(cell)
                    changed=True
            done=sum(c["status"]=="completed" for c in state.values())
            failed={cell_name(k):c["error"] for k,c in state.items() if c["status"]=="failed"}
            terminal=done+len(failed)==len(cells) or (bool(errors) and not active and not live_refs
                    and all((k[0],k[2]) in errors or (k in state and state[k]["status"] in ("completed","failed")) for k in cells))
            if changed or stopped or terminal or time.monotonic()-last_report>=12:
                elapsed=prior+time.monotonic()-began
                remaining=0.
                for cell in cells:
                    key,_,seed=cell
                    ref=refs.get((key,seed))
                    c=state.get(cell,{})
                    cap=ref["T_R"] if ref else BUDGETS[key][1]
                    if c.get("status") not in ("completed","failed"):
                        a=c.get("active")
                        consumed=c.get("spent",0.)+(max(0.,min(now,a["deadline"])-a["started"]) if a else 0.)
                        remaining+=max(0.,cap-consumed)
                ref_remaining=0.
                for key in CASES:
                    for seed in (2,3):
                        if (key,seed) in refs:
                            continue
                        log=reference_root(key,seed,out)/"status.json"
                        snapshot=read(log)["summary"].get(key,{}) if log.is_file() else {}
                        ref_remaining+=snapshot.get("remaining_allowance_s",BUDGETS[key][1])
                source_status=read(ORIGINAL/"status.json")
                source_gate=source_status["estimated_remaining_seconds"] if any((k,1) not in refs for k in CASES) else 0.
                estimate=max(source_gate,(remaining+ref_remaining)/lanes,ref_remaining/ref_lanes)
                mode="paused" if stopped else ("failed" if failed or errors else "finished") if terminal else "running"
                stats=dict(mode=mode,updated=timestamp(now),elapsed_seconds=elapsed,estimated_remaining_seconds=estimate,
                    estimated_total_seconds=elapsed+estimate,planned_finish=timestamp(now+estimate),
                    basis="Unreleased references use nominal long caps, released comparator budgets use actual T_R; lane-based forecast, hits may finish earlier and reference dependencies may delay release.",
                    refs_ready=len(refs),refs_expected=15,comparator_expected=len(cells),completed=done,
                    failures=failed,reference_failures={str(k):v for k,v in errors.items()},active=[cell_name(k) for k in active],
                    active_new_references=[f"{k}__s{s}" for k,s in live_refs],waiting_for_reference=sum((k,s) not in refs for k,_,s in cells))
                save(out/"status.json",stats)
                print(f"{stats['updated']} {mode} | references {len(refs)}/15 | controls {done}/{len(cells)} | failed {len(failed)+len(errors)} | active {', '.join(stats['active'])} | elapsed {duration(elapsed)} total~{duration(elapsed+estimate)} left~{duration(estimate)}",flush=True)
                last_report=time.monotonic()
            if stopped:
                for cell,c in state.items():
                    if c["status"]=="observing" and c.get("until") is not None:
                        c["observation_left"]=max(0.,c["until"]-time.time())
                        c["until"]=None
                        save(out/"cells"/cell_name(cell)/"state.json",c)
                for cell in active:
                    c=state[cell]
                    f=out/"cells"/cell_name(cell)
                    io.stop(handles.get(cell) or process_for(f,c["active"]))
                    settle(f,c,"pause",refs[cell[0],cell[2]])
                for key,seed in live_refs:
                    (reference_root(key,seed,out)/"pause.request").touch()
                return 130
            if terminal:
                return int(bool(failed or errors))
            time.sleep(.7)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="action",required=True)
    r=sub.add_parser("run")
    r.add_argument("--output",type=Path,default=OUTPUT)
    w=sub.add_parser("worker")
    w.add_argument("folder",type=Path)
    w.add_argument("token")
    a=p.parse_args()
    if a.action=="worker":
        raise SystemExit(worker(a.folder.resolve(),a.token))
    raise SystemExit(control(a.output.resolve()))
