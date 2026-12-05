"""Continue only the 15 qualified E6 units in place, using the original charged clocks."""
import time
import campaign as c
import supervise_managed as managed
import supervise_recycling as recycling


if __name__=="__main__":
    root=c.OUTPUT
    c.CASES=("E6",)
    c.SLOTS=4
    c.PEAK_GIB={"E6":2.5}
    c.launch,c.recover_processes,c.tasks=managed.launch,managed.recover,managed.tasks
    c.check_endpoint=recycling.audited_check
    with c.locked(root/"controller.lock"):
        prior=c.read(root/"workers.json",{})
        if any(not k.startswith("E6__") and c.running(row["pid"],row["birth_s"]) for k,row in prior.items()):
            raise RuntimeError("Original native tasks are not yet quarantined")
        c.save(root/"enabled_cases.json",["E6"])
        state=c.read(root/"status.json",{})
        state["completed_wall_s"]={k:v for k,v in state.get("completed_wall_s",{}).items() if k.startswith("E6__")}
        c.save(root/"status.json",state)
        while True:
            try:
                c.supervise(root)
                break
            except recycling.CompletedWindowRecycle as exc:
                print(f"Reattached E6 pool after verified completed-window recycle: {exc}",flush=True)
