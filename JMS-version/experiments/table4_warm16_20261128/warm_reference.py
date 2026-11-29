"""Stage-resumable 16-wafer RL-DMCT references with a shared archival start."""
import argparse
import math
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUTPUT = JMS / "results/table4_warm16_20261128"
LEX = HERE.parent / "lex_campaign_20261127"
sys.path.insert(0, str(LEX))
import runner
from runner import read, save, sha

KEYS = ("n16_h3", "n16_h10")
A_CAP = 300.
TOTAL_CAP = 600.
PATIENCE = 120.
NODES = 100
EPS = runner.EPS


def root_for(case, seed, output):
    if case not in KEYS or seed not in (1, 2, 3):
        raise ValueError("Unregistered case or seed")
    return Path(output).resolve() / "references" / f"{case}__s{seed}"


def specification(case, seed, output):
    from warm_inputs import warm_spec
    spec = dict(warm_spec(case, output=output), seed=seed, training_seed=1,
                memory_mib=10000, stall_nodes=NODES, patience_seconds=PATIENCE)
    cert = spec["initial_certificate"]
    if (not cert["certified"] or cert["original_rows"] <= 0 or cert["physical_checks"] <= 0
            or cert["input_sha256"] != spec["input_sha256"]
            or not 0 <= spec["preparation_seconds"] < A_CAP):
        raise ValueError("Missing registered feasible warm start or invalid setup charge")
    return spec


def pin(file, value):
    if file.exists():
        if read(file) != value:
            raise ValueError(f"Reference registration mismatch at {file}")
    else:
        save(file, value)


def initialize(root, key, seed, output):
    spec = specification(key, seed, output)
    folder = root / key
    pin(folder / "spec.json", spec)
    pin(root / "manifest.json", dict(
        key=key, seed=seed, training_seed=1, input_sha256=spec["input_sha256"],
        spec_sha256=sha(folder/"spec.json"), preparation_seconds=spec["preparation_seconds"],
        programs={p.relative_to(JMS).as_posix(): sha(p) for p in
                  (Path(__file__), HERE/"warm_inputs.py", LEX/"runner.py", LEX/"solver.py")},
        budgets=[A_CAP, TOTAL_CAP], patience_seconds=PATIENCE, stall_nodes=NODES,
        frozen_dependencies=runner.dependencies()))
    if (folder/"case.json").exists():
        return read(folder/"case.json")
    prep = spec["preparation_seconds"]
    metrics = spec["initial_certificate"]["metrics"]
    # This endpoint is backed by the shared native row certificate before the
    # first search. Use it even if the worker is interrupted during model setup.
    record = dict(stage="A", valid=True, metrics=metrics, certified_global=False,
                  global_lower=spec["lb_A"], target_gap=0., stall_nodes=NODES,
                  original_rows_checked=spec["initial_certificate"]["original_rows"],
                  stop_reason="certified_warm_start", initial_certificate=spec["initial_certificate"])
    sched = read(JMS/spec["start_schedule"])
    ptr = runner.write_witness(folder, "A", record, sched, None)
    c = dict(key=key, n=16, state="queued", stage="A", stages={}, active=None,
             elapsed_seconds=prep, phase_start_seconds=0., stage_start_seconds=0.,
             last_improvement_seconds=prep, best_primary=metrics["cmax"], best_secondary=metrics["secondary"],
             budgets=dict(latest_A_handoff_s=A_CAP,case_wall_s=TOTAL_CAP), primary_cap=None,
             final_endpoint=ptr, frontier=[], retries=0, recovery_endpoint=None)
    runner.archive(folder, c, ptr)
    save(folder/"case.json",c)
    return c


def worker(folder, token):
    import solver
    optimize = solver._optimize
    record = solver.Archive.record

    def limits(x, observer, deadline):
        # Apply the node rule only to the stage search, after feasible lifting.
        # SPBS's five local neighborhoods retain their existing 60 s allowance.
        x.model.setLongintParam("limits/stallnodes", NODES if observer.track_dual else -1)
        return optimize(x, observer, deadline)

    def stage_record(archive, reason):
        return dict(record(archive, reason), stall_nodes=NODES, patience_seconds=PATIENCE)

    with patch.object(solver, "_optimize", limits), patch.object(solver.Archive, "record", stage_record):
        return runner.worker(folder, token)


def launch(folder, c):
    stage = c["stage"]
    cap = A_CAP if stage == "A" else TOTAL_CAP
    if stage in ("B1", "B2"):
        share = .1 if stage == "B1" else .6
        cap = min(cap, c["stage_start_seconds"] + share*(TOTAL_CAP-c["phase_start_seconds"]))
    now = time.time()
    a = dict(token=uuid.uuid4().hex, started=now, deadline=now+max(0., cap-c["elapsed_seconds"]),
             prior=c["elapsed_seconds"], stage=stage)
    changes = dict(spbs_seconds=max(0., 60. - (a["prior"]-c["phase_start_seconds"]))
                   if stage=="A" else 0.)
    if c["primary_cap"] is not None:
        changes["primary_cap"] = c["primary_cap"]
    source = c["recovery_endpoint"] or c["final_endpoint"]
    previous = runner.load_endpoint(folder, source)["record"]
    if previous.get("spbs_completed"):
        changes["spbs_seconds"] = 0.
    plan = dict(a, spec_overrides=changes, source=source)
    att = folder/"attempts"/a["token"]
    save(att/"plan.json", plan)
    c.update(active=a, state="running", processed=[])
    save(folder/"case.json", c)
    env = os.environ.copy()
    env.update(dict.fromkeys(("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS",
                              "NUMEXPR_NUM_THREADS","BLIS_NUM_THREADS"),"1"))
    with (att/"worker.log").open("ab") as log:
        subprocess.Popen([sys.executable,"-B","-u",str(Path(__file__).resolve()),"--worker",str(folder),a["token"]],
                         env=env, stdout=log, stderr=subprocess.STDOUT)


def limit_epoch(c):
    a = c["active"]
    stall = a["started"] + c["last_improvement_seconds"] + PATIENCE-a["prior"]
    return min(stall, a["deadline"]), stall<=a["deadline"]


def consume(folder, c):
    a = c["active"]
    directory = folder/"attempts"/a["token"]/"checkpoints"
    pending = [read(f) for f in directory.glob("*.json") if f.stem not in c["processed"]]
    for receipt in sorted(pending, key=lambda r: (r["epoch"],r["endpoint"])):
        pointer, epoch = receipt["endpoint"], receipt["epoch"]
        c["processed"].append(Path(pointer).parent.name)
        if epoch > limit_epoch(c)[0]:
            continue
        rec = runner.load_endpoint(folder, pointer)["record"]
        if rec["stage"]!=c["stage"] or rec["stall_nodes"]!=NODES:
            raise ValueError(f"Unregistered stage record: {pointer}")
        p,b = (rec["metrics"][k] for k in ("cmax","secondary"))
        native = rec.get("original_rows_checked",0)>0
        if native:
            better_a = p < c["best_primary"]-EPS
            better_b = abs(p-c["best_primary"]) <= EPS and b < c["best_secondary"]-EPS
            if better_a or (c["stage"]!="A" and better_b):
                c.update(last_improvement_seconds=a["prior"]+epoch-a["started"],
                         best_primary=p,best_secondary=b)
            runner.archive(folder,c,pointer)
        c["latest"] = pointer
    if pending:
        save(folder/"case.json",c)


def settle(folder, c, reason, end):
    a = c["active"]
    end = min(end, limit_epoch(c)[0])
    c["elapsed_seconds"] = a["prior"]+max(0., end-a["started"])
    ptr = c.pop("latest",None)
    record = runner.load_endpoint(folder,ptr)["record"] if ptr else {}
    if reason in ("paused","lost"):
        if reason=="lost":
            c["retries"]+=1
        c.update(state="failed" if c["retries"]>1 else "queued",
                 recovery_endpoint=ptr or c["recovery_endpoint"])
    else:
        if reason=="returned":
            reason=record.get("stop_reason","worker_error")
        stage=c["stage"]
        c["stages"][stage] = dict(endpoint=ptr, stop_reason=reason,
            elapsed_seconds=c["elapsed_seconds"]-c["stage_start_seconds"],
            certified_global=bool(record.get("certified_global")), final_at_stage=c["final_endpoint"])
        c.update(stage_start_seconds=c["elapsed_seconds"], recovery_endpoint=None)
        if reason=="worker_error":
            c["state"]="failed"
        elif stage=="A":
            best=runner.load_endpoint(folder,c["final_endpoint"])["record"]["metrics"]
            c.update(stage="B1",state="queued",primary_cap=best["cmax"],
                     phase_start_seconds=c["elapsed_seconds"],last_improvement_seconds=c["elapsed_seconds"],
                     best_primary=best["cmax"],best_secondary=best["secondary"])
        elif (stage=="B3" or reason in ("wall_stagnation","stallnodelimit")
              or record.get("certified_global") or c["elapsed_seconds"]>=TOTAL_CAP-1e-6):
            c["state"]="completed"
        else:
            c.update(stage=runner.STAGES[runner.STAGES.index(stage)+1],state="queued")
    c["active"]=None
    c.pop("processed",None)
    save(folder/"attempts"/a["token"]/"accounting.json",dict(charged_seconds=c["elapsed_seconds"]-a["prior"],
         reason=reason,endpoint=ptr,accounted_until=end))
    save(folder/"case.json",c)


def run(case,seed,output):
    root=root_for(case,seed,output)
    folder=root/case
    with runner.controller_lock(root/"controller.lock") as owner:
        if not owner:
            return 0
        c=initialize(root,case,seed,output)
        while c["state"] not in ("completed","failed"):
            pause=(root/"pause.request").exists()
            if not c["active"]:
                if pause:
                    (root/"pause.request").unlink(missing_ok=True)
                    return 130
                launch(folder,c)
            a=c["active"]
            consume(folder,c)
            cutoff, stalled=limit_epoch(c)
            now=time.time()
            att=folder/"attempts"/a["token"]
            finished=read(att/"finish.json") if (att/"finish.json").exists() else None
            proc=runner.process_for(folder,a)
            if finished and finished["ended"]<=cutoff:
                consume(folder,c)
                outcome=finished["outcome"]
                settle(folder,c,"returned" if outcome=="returned" else "lost" if outcome=="interrupted" else "worker_error",
                       finished["ended"])
            elif now>=cutoff or pause:
                # Only stop the worker bearing this attempt's PID/creation-time/token.
                if not proc and not finished and now-a["started"]<10.:
                    time.sleep(.1)
                    continue
                runner.stop_owned(proc)
                consume(folder,c)
                cutoff,stalled=limit_epoch(c)
                # A just-written on-time improvement can extend the deadline
                # while the supervisor is stopping this attempt. In that case
                # continue the phase from its checkpoint with cumulative time.
                reason="paused" if now<cutoff else "wall_stagnation" if stalled else "wall_limit"
                settle(folder,c,reason,min(now,cutoff))
            elif not proc and now-a["started"]>10.:
                settle(folder,c,"lost",now)
            else:
                time.sleep(.2)
        return int(c["state"]=="failed")


def read_reference(case,seed,output=OUTPUT):
    from campaign_audit import audit_endpoint
    root=root_for(case,seed,output)
    folder=root/case
    state=folder/"case.json"
    if not state.is_file():
        return None
    c=read(state)
    if c["state"]=="failed":
        raise RuntimeError(f"Failed warm reference at {folder}")
    if c["state"]!="completed":
        return None
    spec=specification(case,seed,output)
    manifest=read(root/"manifest.json")
    if (read(folder/"spec.json")!=spec or manifest["spec_sha256"]!=sha(folder/"spec.json")
            or manifest["budgets"]!=[A_CAP,TOTAL_CAP] or manifest["stall_nodes"]!=NODES
            or manifest["patience_seconds"]!=PATIENCE or c["active"]
            or any(sha(JMS/p)!=h for p,h in manifest["programs"].items())):
        raise ValueError("Warm reference registration mismatch")
    t=c["elapsed_seconds"]
    stages=list(c["stages"])
    if (len(stages)<2 or stages!=list(runner.STAGES)[:len(stages)]
            or not math.isclose(sum(s["elapsed_seconds"] for s in c["stages"].values()),t,abs_tol=.01)
            or not 0 < t <= TOTAL_CAP+.01 or c["stages"]["A"]["elapsed_seconds"]>A_CAP+.01):
        raise ValueError("Stage ledger or cumulative wall-clock cap mismatch")
    ptr=c["final_endpoint"]
    meta=runner.load_endpoint(folder,ptr)
    best=audit_endpoint(folder,ptr,case)
    if (best["cmax"]>c["primary_cap"]+EPS or best["cmax"]>spec["start_score"]["cmax"]+EPS
            or meta["record"].get("original_rows_checked",0)<=0):
        raise ValueError("The warm reference is missing a verified, protected incumbent")
    endpoint=folder/ptr
    return dict(case=case,seed=seed,status="ready",training_seed=1, protocol="warm16_100nodes_120seconds",
        f_A=best["cmax"],f_B=best["secondary"],fA_R=best["cmax"],T_R=t,elapsed_seconds=t,
        endpoint=str(endpoint),endpoint_sha256=sha(endpoint),input_sha256=spec["input_sha256"],
        schedule_path=str(endpoint.with_name("schedule.json.gz")),schedule_sha256=best["schedule_sha256"],
        assignment_sha256=meta["hashes"].get("assignment.json.gz"),physical_checks=best["physical_checks"],
        registered_latest_handoff_seconds=A_CAP,registered_total_budget_seconds=TOTAL_CAP,
        primary_handoff_cap=c["primary_cap"],stage_summary=c["stages"],
        manifest_sha256=sha(root/"manifest.json"),case_sha256=sha(state))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker",nargs=2,metavar=("FOLDER","TOKEN"))
    parser.add_argument("--case",choices=KEYS)
    parser.add_argument("--seed",type=int,choices=(1,2,3))
    parser.add_argument("--output",type=Path,default=OUTPUT)
    opts=parser.parse_args()
    if opts.worker:
        raise SystemExit(worker(Path(opts.worker[0]),opts.worker[1]))
    if opts.case is None or opts.seed is None:
        parser.error("select --case and --seed")
    raise SystemExit(run(opts.case,opts.seed,opts.output))
