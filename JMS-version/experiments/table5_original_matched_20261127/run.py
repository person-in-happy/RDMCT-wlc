"""Visible, resumable paired ablation on the original single manuscript instance."""
import argparse
import csv
import io
import os
from pathlib import Path
import sys
import time
import uuid
import psutil

from adapter import HERE, KEY, JMS, LEX, MATCHED, ARMS, OUT, SEEDS, long, reference, spec, read, save, sha
from control_job import matched
from records import read_cell

PROTOCOL="table5_original_front_first_n4_h10_10000"
PYREF=HERE/"reference_job.py"
PYCONTROL=HERE/"control_job.py"
original_work_process=matched.work_process


def dispatch(args,log=None):
    if Path(args[0]).name=="controller.py" and args[1]=="worker":
        return original_work_process([PYCONTROL,*args[2:]],log)
    return original_work_process(args,log)


def ref_roots(out):
    found={}
    for p in psutil.process_iter(["name","cmdline"]):
        args=p.info["cmdline"] or []
        if "--seed" not in args or str(PYREF) not in args:
            continue
        dest=Path(args[args.index("--output")+1]).resolve() if "--output" in args else OUT
        if dest==out:
            found[int(args[args.index("--seed")+1])]=p
    return found


def register(out):
    files=[PYREF,PYCONTROL,HERE/"adapter.py",LEX/"runner.py",LEX/"solver.py",
           *[MATCHED/n for n in ("controller.py","target_methods.py","target_native.py","ablation.py")],
           JMS/"results/table5_one_percent_20261124/protocol.json"]
    manifest=dict(protocol_id=PROTOCOL,case=KEY,seeds=SEEDS,arms=ARMS,workers=2,
                  A_handoff=3600,total=5400,absolute_target_guard_s=1.001e-6,
                  dependencies=long.dependencies(),files={str(f.relative_to(JMS)):sha(f) for f in files})
    path=out/"manifest.json"
    if path.is_file():
        import json
        if read(path)!=json.loads(json.dumps(manifest)):
            raise ValueError("A frozen original-case solver, input protocol or policy changed")
    else:
        save(path,manifest)


def write_publication(output,refs,rows):
    data=dict(protocol_id=PROTOCOL,case=KEY,H=10,horizon=10000,refs=list(refs.values()),rows=list(rows.values()),
              complete=len(refs)==3 and len(rows)==12)
    save(output/"publication.json",data)
    if rows:
        stream=io.StringIO(newline="")
        writer=csv.DictWriter(stream,fieldnames=list(next(iter(rows.values()))))
        writer.writeheader()
        writer.writerows(rows.values())
        f=output/(".rows."+uuid.uuid4().hex+".tmp")
        f.write_text(stream.getvalue(),encoding="utf-8-sig")
        f.replace(output/"by_seed.csv")


def initialize(out,seed,method,ref):
    folder=out/"cells"/f"{KEY}__{method}__s{seed}"
    cached=spec(seed,method)
    # A historical SPBS endpoint is safe if it cannot meet this seed's target.
    # Otherwise start raw, exposing intermediate SPBS feasible solutions to the live observer.
    if cached["cached_spbs"] and cached["start_score"]["cmax"]<=ref["fA_R"]+1.001e-6:
        cached=spec(seed,method,raw=True)
    cell_spec=dict(cached,reference=ref,budget_seconds=ref["T_R"],handoff_seconds=3600.,spbs_seconds=60.)
    if (folder/"spec.json").is_file() and read(folder/"spec.json")!=cell_spec:
        raise ValueError("Saved original-case control has a different reference or input")
    save(folder/"spec.json",cell_spec)
    path=folder/"state.json"
    if not path.is_file():
        save(path,dict(status="queued",active=None,spent=cached["preparation_seconds"],endpoint=None,retries=0))
    c=read(path)
    if c["status"]=="observing" and c.get("until") is None:
        c["until"]=time.time()+c.pop("observation_left")
        save(path,c)
    return folder,c


def run(output):
    with long.controller_lock(output/"controller.lock") as owner:
        if not owner:
            print("Original Table 5 controller is already running.",flush=True)
            return 0
        register(output)
        matched.work_process=dispatch
        refs,rows,cells,errors={},{},{},{}
        began=time.monotonic()
        prior=read(output/"status.json")["elapsed_seconds"] if (output/"status.json").is_file() else 0.
        previous_pub=None
        last=-float("inf")
        while True:
            now=time.time()
            live=ref_roots(output)
            stopped=(output/"pause.request").is_file()
            try:
                for seed in SEEDS:
                    source=output/"references"/f"s{seed}"
                    statefile=source/KEY/"case.json"
                    if seed not in refs and statefile.is_file():
                        state=read(statefile)["state"]
                        if state=="failed":
                            errors[f"reference_s{seed}"]="Reference solver failed"
                        elif state=="completed":
                            refs[seed]=reference(seed,output)
                    if seed not in refs:
                        continue
                    ref=refs[seed]
                    for method in ARMS:
                        ident=seed,method
                        if ident not in cells:
                            cells[ident]=initialize(output,seed,method,ref)
                        folder,c=cells[ident]
                        if (folder/"result.json").is_file():
                            if ident not in rows:
                                rows[ident]=read_cell(seed,method,output,ref)
                                c.update(status="completed",active=None)
                            continue
                        if c["status"]=="observing" and now>=c["until"]:
                            matched.emit_result(folder,c,ref,"time_limit")
                            continue
                        if c["status"]=="failed":
                            errors[folder.name]=c.get("error","worker failed")
                        if not c.get("active"):
                            continue
                        a=c["active"]
                        proc=long.process_for(folder,a)
                        at=folder/"attempts"/a["token"]
                        if (at/"exit.json").is_file():
                            reason="returned" if read(at/"exit.json")["ok"] else "worker_error"
                        elif stopped or now>=a["deadline"]+12:
                            matched.io.stop(proc)
                            reason="pause" if stopped else "time_limit"
                        elif now>a["started"]+12 and (proc is None or not proc.is_running()):
                            reason="lost"
                        else:
                            continue
                        matched.settle(folder,c,reason,ref)
                active=sum(bool(c["active"]) for folder,c in cells.values())
                nslots=2-len(live)-active
                if stopped:
                    (output/"pause.request").unlink(missing_ok=True)
                    for seed in live:
                        (output/"references"/f"s{seed}"/"pause.request").touch()
                    for folder,c in cells.values():
                        if c["status"]=="observing" and c.get("until") is not None:
                            c.update(observation_left=max(0.,c["until"]-now),until=None)
                            save(folder/"state.json",c)
                elif not errors and psutil.virtual_memory().available>=4*1024**3:
                    for seed in SEEDS:
                        if seed in refs or seed in live or nslots<=0:
                            continue
                        source=output/"references"/f"s{seed}"
                        source.mkdir(parents=True,exist_ok=True)
                        with (source/"controller.log").open("ab") as f:
                            live[seed]=dispatch([PYREF,"--seed",seed,"--output",output],f)
                        nslots-=1
                    for (seed,method),(folder,c) in cells.items():
                        if nslots>0 and c["status"]=="queued":
                            matched.launch(folder,c,refs[seed])
                            nslots-=1
            except KeyboardInterrupt:
                (output/"pause.request").touch()
                continue
            observed=(len(refs),len(rows))
            if observed!=previous_pub:
                write_publication(output,refs,rows)
                previous_pub=observed
            complete=observed==(3,12)
            mode="paused" if stopped else "failed" if errors else "finished" if complete else "running"
            if mode!="running" or time.monotonic()-last>=10:
                load=0.
                critical=0.
                for seed in SEEDS:
                    ref=refs.get(seed)
                    sh=output/"references"/f"s{seed}"/"status.json"
                    refleft=0. if ref else (read(sh)["summary"][KEY]["remaining_allowance_s"] if sh.is_file() else 5400.)
                    load+=refleft
                    for method in ARMS:
                        c=cells.get((seed,method),(None,{}))[1]
                        spent=c.get("spent",0.)
                        a=c.get("active")
                        if a:
                            spent+=max(0.,min(now,a["deadline"])-a["started"])
                        limit=ref["T_R"] if ref else 5400.
                        left=0. if (seed,method) in rows else max(0.,limit-spent)
                        load+=left
                        critical=max(critical,refleft+left)
                remaining=max(load/2,critical) if not complete else 0.
                elapsed=prior+time.monotonic()-began
                state=dict(mode=mode,updated=long.timestamp(now),completed=len(rows),expected=12,
                           references_ready=len(refs),references_expected=3,errors=errors,
                           active_references=sorted(live),running_controls=[f.name for f,c in cells.values() if c["active"]],
                           elapsed_seconds=elapsed,estimated_remaining_seconds=remaining,
                           estimated_total_seconds=elapsed+remaining,projected_finish=long.timestamp(now+remaining),
                           basis="Two shared slots; unreleased references use 5400 s; controls use actual paired T_R when ready. Early hits and proofs shorten completion; memory or queue imbalance can extend it.")
                save(output/"status.json",state)
                print(f"{state['updated']} {mode} | refs {len(refs)}/3 | controls {len(rows)}/12 | failures {len(errors)} | "
                      f"refs running {sorted(live)}, controls {state['running_controls']} | elapsed {long.duration(elapsed)} "
                      f"total~{long.duration(elapsed+remaining)} remaining~{long.duration(remaining)}",flush=True)
                last=time.monotonic()
            if mode!="running":
                return {"paused":130,"failed":1,"finished":0}[mode]
            time.sleep(1.5)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=("run","status"))
    p.add_argument("--output",type=Path,default=OUT)
    args=p.parse_args()
    if args.action=="status":
        print(read(args.output/"status.json"))
    else:
        raise SystemExit(run(args.output.resolve()))
