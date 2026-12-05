"""Use the qualified E6 model-lifetime wrapper and resume interrupted E6 cells first."""
import time

import campaign as c
import supervise_recycling as recycling

MANAGED = c.HERE/"managed_e6_worker.py"
original_launch, original_recover, original_tasks = c.launch,c.recover_processes,c.tasks
original_admit = c.admit


def launch(base,key,identity,attempt):
    old=c.WORKER
    try:
        if identity[0]=="E6":
            c.WORKER=MANAGED
        row=original_launch(base,key,identity,attempt)
        return dict(row,entrypoint=c.WORKER.name)
    finally:
        c.WORKER=old


def recover(base,all_tasks,recorded):
    active = original_recover(base,all_tasks,recorded)
    old=c.WORKER
    try:
        c.WORKER=MANAGED
        return original_recover(base,all_tasks,active)
    finally:
        c.WORKER=old


def tasks():
    original=original_tasks()
    def rank(key):
        directory=c.cell(c.OUTPUT,key)
        pulse=c.read(directory/"pulse.json",{})
        resume_e6=original[key][0]=="E6" and not (directory/"result.json").exists() and pulse.get("used_s",0)>0
        return (0,-pulse["used_s"]) if resume_e6 else (1,0.)
    return {k:original[k] for k in sorted(original,key=rank)}


def admit(case,active_cases,spare,peaks):
    # At most one additional lane for an E6 resumption while no other E6 is
    # running. Every lane still reserves both future growth and 4.5 GiB headroom.
    if len(active_cases)>=7 and (case!="E6" or "E6" in active_cases):
        return False
    return original_admit(case,active_cases,spare,peaks)


if __name__=="__main__":
    c.launch,c.recover_processes,c.tasks,c.admit=launch,recover,tasks,admit
    c.SLOTS=8
    c.PEAK_GIB["E6"]=2.5
    base=c.OUTPUT
    with c.locked(base/"controller.lock"):
        repair=base/"managed_supervisor_transition.json"
        if not repair.exists():
            status=c.read(base/"status.json",{})
            prior=status.get("estimated_peak_GiB",{}).copy()
            previous=c.read(base/"workers.json",{})
            if any(k.startswith("E6__") and c.running(r["pid"],r["birth_s"]) for k,r in previous.items()):
                raise RuntimeError("Transition requires any old E6 workers to reach a saved window first")
            c.save(repair,dict(epoch_s=time.time(),old_estimated_peak_GiB=prior,new_E6_admission_GiB=2.5,
                               unaffected_workers=previous,ordinary_lanes=7,max_with_E6_recovery=8,
                               reserve_GiB=c.RESERVE_GIB,
                               basis="E6 model lifetime qualification; update actual peak from live managed workers."))
            if prior:
                status["estimated_peak_GiB"]=dict(prior,E6=2.5)
                c.save(base/"status.json",status)
        c.check_endpoint=recycling.audited_check
        while True:
            try:
                c.supervise(base)
                break
            except recycling.CompletedWindowRecycle as exc:
                print(f"Verified {exc} memory-recycle receipt; reattaching the remaining active workers.",flush=True)
