"""Verify physical schedules, original model assignments, settings and paired selector results."""
import csv
import re
from pathlib import Path
from statistics import mean
import time

from run import BASE, CASES, HERE, JMS, OUT, prepare, published
import report


def write_csv(path, rows):
    temp=path.with_suffix(".tmp")
    with temp.open("w",encoding="utf-8-sig",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def check_pair(case, seed):
    name=f"{case}__s{seed}"
    source=published(case)
    roots=[source/"references"/name, OUT/"references"/name]
    old,new=[prepare.read(p/"manifest.json") for p in roots]
    for field in ("key","seed","training_seed","input_sha256","preparation_seconds","budgets","patience_seconds","stall_nodes"):
        if old[field]!=new[field]:
            raise ValueError(f"{name} unpaired {field}")
    a,b=old["frozen_dependencies"],new["frozen_dependencies"]
    diffs={k for k in a.keys()|b.keys() if a.get(k)!=b.get(k)}
    if not diffs.issubset({"pointer_net.py","pointer_net_end_token.py"}) or (case=="n4_h3" and diffs):
        raise ValueError(f"{name} unexpected model or solver dependencies: {diffs}")
    specs=[prepare.read(p/case/"spec.json") for p in roots]
    ignored={"start_schedule","preparation","initial_certificate","selector_ablation","selector_worker_sha256"}
    if {k:v for k,v in specs[0].items() if k not in ignored}!={k:v for k,v in specs[1].items() if k not in ignored}:
        raise ValueError(f"{name} search interventions besides the selector")
    if specs[1].get("selector_ablation")!="SCIP_default" or specs[1]["selector_worker_sha256"]!=prepare.digest(HERE/"selector_worker.py"):
        raise ValueError(f"{name} missing selector registration")
    logs={}
    for method,root in zip(("RL-DMCT-S","SCIP_default"),roots):
        logs[method]=dict(callbacks=0, small_callbacks=0, fallbacks=0, default_installations=0)
        for attempt in (root/case/"attempts").iterdir():
            stage=prepare.read(attempt/"plan.json")["stage"]
            log=attempt/"worker.log"
            data=log.read_bytes()
            counts=[int(v) for v in re.findall(rb"len cuts:\s*(\d+)",data)]
            note=attempt/"selection.json"
            if counts and stage!="A":
                raise ValueError("A Python selector ran inside a secondary stage")
            logs[method]["callbacks"]+=len(counts)
            logs[method]["small_callbacks"]+=sum(v<=2 for v in counts)
            logs[method]["fallbacks"]+=data.count(b"learned cut selector failed")
            if note.exists():
                mark=prepare.read(note)
                if stage!="A" or mark["selector"]!="SCIP_default" or mark["custom_plugin_installed"] or mark["seed"]!=seed:
                    raise ValueError("Invalid default-selector attempt evidence")
                logs[method]["default_installations"]+=1
    if diffs and (logs["RL-DMCT-S"]["small_callbacks"] or logs["RL-DMCT-S"]["fallbacks"]):
        raise ValueError(f"{name} archived policy hit the old short-candidate bug; obtain a corrected learned reference")
    if logs["SCIP_default"]["callbacks"] or logs["SCIP_default"]["fallbacks"] or logs["RL-DMCT-S"]["default_installations"]:
        raise ValueError(f"{name} selector policy contamination")
    return logs, sorted(diffs)


def endpoint(case,seed,method,out,ref,session):
    name=f"{case}__s{seed}"
    folder=out/"references"/name/case
    manifest=folder.parent/"manifest.json"
    state=prepare.read(folder/"case.json")
    spec=prepare.prepared_spec(case,seed,out)
    path=Path(ref["schedule_path"])
    if (state["state"]!="completed" or state["active"] or prepare.digest(manifest)!=ref["manifest_sha256"]
            or prepare.digest(folder/"case.json")!=ref["case_sha256"]
            or prepare.digest(Path(ref["endpoint"]))!=ref["endpoint_sha256"] or prepare.digest(path)!=ref["schedule_sha256"]
            or spec["input_sha256"]!=ref["input_sha256"] or state["stages"]!=ref["stage_summary"]
            or abs(state["elapsed_seconds"]-ref["T_R"])>1e-6
            or ref["T_R"]>ref["registered_total_budget_seconds"]+.01
            or ref["preparation_seconds"]!=spec["preparation_seconds"] or ref["f_A"]>state["primary_cap"]+1.001e-6):
        raise ValueError(f"Invalid run ledger for {method} {name}")
    for stage,data in state["stages"].items():
        rec=prepare.read(folder/data["endpoint"])["record"]
        if (rec["stall_nodes"]!=100 or rec["patience_seconds"]!=300 or rec["target_gap"]!=(.0001 if stage=="A" else .01)):
            raise ValueError(f"Stage settings changed for {name}")
    physical=report.audit.audit_schedule(report.audit.read(path), case)
    if abs(physical["cmax"]-ref["f_A"])>2e-4 or abs(physical["secondary"]-ref["f_B"])>2e-4:
        raise ValueError(f"Physical replay changed the endpoint for {name}")
    native=report.audit.verify_cell(OUT,case,method,seed,path,physical,spec=spec,session=session)
    cert=OUT/native["record"]
    detail=prepare.read(cert)
    if not (native["valid"] and detail["full_original_domain"] and detail["checked_original_rows"]>0
            and prepare.digest(cert.with_name("assignment.json.gz"))==detail["assignment_sha256"]):
        raise ValueError("Missing validated unrestricted assignment")
    return dict(case=case,seed=seed,selector=method,f_A=physical["cmax"],f_B=physical["secondary"],seconds=ref["T_R"],
                prep_seconds=ref["preparation_seconds"],handoff_f_A=ref["primary_handoff_cap"],
                stop=" | ".join(f"{k}:{s['stop_reason']}" for k,s in state["stages"].items()),
                input_sha256=spec["input_sha256"],schedule=path.relative_to(JMS).as_posix(),
                schedule_sha256=ref["schedule_sha256"],source_target=(out/"targets"/(name+".json")).relative_to(JMS).as_posix(),
                physical_checks=physical["physical_checks"],original_rows=detail["checked_original_rows"],
                certificate=native["record"],certificate_sha256=prepare.digest(cert))


def target_on_recorded_path(case,seed,learned,default,session):
    """First recorded validated hit on the frozen search path; never extrapolate after self-stop."""
    tol=1.001e-6
    spec=prepare.prepared_spec(case,seed,OUT)
    folder=OUT/"references"/f"{case}__s{seed}"/case
    target,cap=learned["f_A"],learned["T_R"]
    coverage=min(default["T_R"],cap)
    receipts=[(spec["preparation_seconds"],JMS/spec["start_schedule"],spec["start_score"],"SPBS")]
    if spec["start_score"]["cmax"]>target+tol:
        for attempt in (folder/"attempts").iterdir():
            plan=prepare.read(attempt/"plan.json")
            stop=prepare.read(attempt/"accounting.json")["accounted_until"]
            for recfile in (attempt/"checkpoints").glob("*.json"):
                receipt=prepare.read(recfile)
                epoch=receipt["epoch"]
                if epoch>min(stop,plan["deadline"]):
                    continue
                used=plan["prior"]+epoch-plan["started"]
                if not spec["preparation_seconds"]<=used<=coverage:
                    continue
                ep=folder/receipt["endpoint"]
                witness=prepare.read(ep)
                rec=witness["record"]
                if rec.get("original_rows_checked",0)<=0 or not rec.get("valid"):
                    continue
                schedule=ep.with_name("schedule.json.gz")
                if prepare.digest(schedule)!=witness["hashes"]["schedule.json.gz"]:
                    raise ValueError("Recorded first-target schedule changed")
                receipts.append((used,schedule,rec["metrics"],recfile.relative_to(JMS).as_posix()))
    receipts.sort(key=lambda item:item[0])
    hit=next((r for r in receipts if r[2]["cmax"]<=target+tol),None)
    if hit:
        chosen=hit
        outcome="initial_target" if hit[3]=="SPBS" else "first_certified_checkpoint"
        observable_stop=hit[0]
    else:
        shortest=min(r[2]["cmax"] for r in receipts)
        chosen=min((r for r in receipts if r[2]["cmax"]<=shortest+tol),
                   key=lambda r:(r[2]["secondary"],r[2]["cmax"],r[0]))
        outcome="target_not_reached_by_paired_cap" if default["T_R"]>=cap else "self_stopped_before_paired_cap"
        observable_stop=cap if default["T_R"]>=cap else None
    timestamp,path,sc,receipt=chosen
    physical=report.audit.audit_schedule(report.audit.read(path),case)
    if abs(physical["cmax"]-sc["cmax"])>2e-4 or abs(physical["secondary"]-sc["secondary"])>2e-4:
        raise ValueError("Recorded target interval metrics do not replay")
    cert=report.audit.verify_cell(OUT,case,"trajectory_observation",seed,path,physical,spec=spec,session=session)
    return dict(case=case,seed=seed,reference_f_A=target,reference_seconds=cap,common_preparation_s=spec["preparation_seconds"],
                default_actual_seconds=default["T_R"],observed_through_s=coverage,outcome=outcome,
                first_hit_or_cutoff_s=observable_stop,chosen_incumbent_observed_s=timestamp,
                observed_f_A=physical["cmax"],observed_f_B=physical["secondary"],source_receipt=receipt,
                schedule=path.relative_to(JMS).as_posix(),certificate=cert["record"])


def main():
    rows=[]
    paired=[]
    target_observations=[]
    started=time.monotonic()
    for case in sorted(CASES,key=lambda c:(int(c.split("_")[0][1:]),int(c.split("h")[1]))):
        cfg=prepare.prepared_spec(case,1,OUT)["config"]
        session=report.audit.NativeSession(cfg)
        try:
            for seed in (1,2,3):
                logs,diffs=check_pair(case,seed)
                sides=[]
                refs=[]
                for method,out in (("RL-DMCT-S",published(case)),("SCIP_default",OUT)):
                    ref=prepare.read(out/"targets"/f"{case}__s{seed}.json")
                    refs.append(ref)
                    row=endpoint(case,seed,method,out,ref,session)
                    row.update(logs[method],historical_dependency_diff=",".join(diffs))
                    rows.append(row)
                    sides.append(row)
                    print(f"{len(rows)}/30 certified: {case} {seed} {method} ({row['f_A']:.3f}, {row['f_B']:.3f})",flush=True)
                r,d=sides
                paired.append(dict(case=case,seed=seed,delta_f_A=d["f_A"]-r["f_A"],
                                   delta_f_B=d["f_B"]-r["f_B"],delta_seconds=d["seconds"]-r["seconds"]))
                target_observations.append(target_on_recorded_path(case,seed,*refs,session))
                prepare.store(OUT/"validation_status.json",dict(verified=len(rows),expected=30,
                              estimated_remaining_s=(time.monotonic()-started)*(30-len(rows))/len(rows)))
        finally:
            session.close()
    summary=[]
    for case in dict.fromkeys(r["case"] for r in rows):
        for method in ("RL-DMCT-S","SCIP_default"):
            sample=[r for r in rows if r["case"]==case and r["selector"]==method]
            summary.append(dict(case=case,selector=method,mean_f_A=mean(r["f_A"] for r in sample),
                mean_f_B=mean(r["f_B"] for r in sample),mean_seconds=mean(r["seconds"] for r in sample),
                learned_callbacks=sum(r["callbacks"] for r in sample),fallbacks=sum(r["fallbacks"] for r in sample)))
    for file,tab in (("by_seed.csv",rows),("paired.csv",paired),("summary.csv",summary),
                     ("first_target_on_recorded_path.csv",target_observations)):
        write_csv(OUT/file,tab)
    prepare.store(OUT/"validation.json",dict(expected=30,physical_and_native_verified=len(rows),distinct_pairs=len(paired),
                  native_new_default_verified=15,full_source_targets_verified=15,protocol_sha256=prepare.digest(OUT/"protocol.json"),
                  code_sha256={p.name:prepare.digest(p) for p in (HERE/"selector_worker.py",HERE/"run.py",Path(__file__))},
                  result_sha256={f:prepare.digest(OUT/f) for f in ("by_seed.csv","paired.csv","summary.csv","first_target_on_recorded_path.csv")},
                  validation_seconds=time.monotonic()-started))
    status=prepare.read(OUT/"status.json")
    status.update(verified=30,remaining_search_s=0,estimated_audit_s=0,
                  total_wall_s=status["elapsed_s"]+time.monotonic()-started)
    prepare.store(OUT/"status.json",status)


if __name__=="__main__":
    main()
