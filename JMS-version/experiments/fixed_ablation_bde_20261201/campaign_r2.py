"""Supervise 30 fresh native trials and report all 45, including qualified E6 trials in place."""
import argparse
import hashlib
from pathlib import Path
import time

import campaign as c

BASE = c.JMS / "results/fixed_ablation_bde_r2_20261201"
E6 = c.OUTPUT
PROOF = c.JMS / "results/fixed_cut_b3_b6_r2_20261201/dispatch_qualification"
NATIVE = ("B6", "D6")
WORKER = c.HERE / "verified_native_worker.py"
_read, _save = c.read, c.save
SOURCE_FILES = ("verified_native_worker.py", "verified_primary.py", "recover_timing.py",
                "native_primary.py", "trial.py", "worker.py", "campaign.py")


def access(operation, *args):
    # Readers on Windows can briefly deny replacement even if both sides
    # exclusively use atomic renames. Keep the registered workers running.
    for index in range(100):
        try:
            return operation(*args)
        except PermissionError:
            if index==99:
                raise
            time.sleep(.1)


def read(path, default=None):
    return access(_read,path,default)


def save(path, value):
    return access(_save,path,value)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def register():
    from freeze_protocol import MANIFEST, validate
    validate()
    proof = {}
    for label in ("full_blocked", "full", "hem", "scip"):
        path = PROOF / label / "receipt.json"
        row = read(path, {})
        if not row.get("approved") or row.get("instance") != "B3":
            raise ValueError(f"Missing SCIP selector dispatch qualification: {path}")
        proof[label] = digest(path)
    record = dict(registered_methods=list(c.ARMS), seeds=list(c.SEEDS), native_cases=list(NATIVE),
                  charged_budget_s=3600, primary_gate_s=3000, process_gate_s=600,
                  source_files={n:digest(c.HERE/n) for n in SOURCE_FILES}, dispatch_qualification=proof,
                  original_snapshot_manifest=digest(MANIFEST), old_native_cells_imported=0,
                  E6_source=E6.relative_to(c.JMS).as_posix())
    path = BASE / "native_protocol.json"
    if path.exists() and read(path) != record:
        raise ValueError("Registered R2 solver, preflight, inputs or original protocol changed")
    if not path.exists():
        save(path, record)


def combine(native):
    window = read(E6/"status.json", {})
    if window.get("total") != 15:
        raise RuntimeError("The retained E6 pool must identify exactly 15 trials")
    now = time.time()
    merged = {}
    for name in ("active", "stages", "completed_wall_s", "failures", "estimated_peak_GiB"):
        merged[name] = {**native.get(name, {}), **window.get(name, {})}
    keys = sorted(set(native["verified_keys"]) | set(window["verified_keys"]))
    eta = max(native["remaining_s"], window["remaining_s"])
    since = read(BASE/"pool_origin.json")["started_epoch_s"]
    elapsed = max(0., now-since)
    merged.update(total=45, completed=len(keys), failed=len(merged["failures"]), verified_keys=keys,
                  enabled_cases=sorted(set(native["enabled_cases"]) | {"E6"}),
                  available_GiB=round(c.psutil.virtual_memory().available/c.GIB,2),
                  thread_limit_per_worker=1, inference_device="CPU",
                  native_pool="native_status.json", E6_pool=(E6/"status.json").relative_to(c.JMS).as_posix(),
                  pool_updated_epoch_s={"native":native["updated_epoch_s"],"E6":window["updated_epoch_s"]},
                  remaining_s=eta, elapsed_s=elapsed, estimated_total_s=elapsed+eta, updated_epoch_s=now,
                  estimate_basis="Maximum of concurrent pool schedules. Each uses measured same-case medians when available, otherwise 3600 s plus overhead. Available memory is shared; starts depend on other pools and may change the estimate.")
    save(BASE/"status.json",merged)
    return merged


def dispatch(base,key,identity,attempt):
    manifest = read(BASE/"native_protocol.json")
    if not manifest or any(digest(c.HERE/name)!=value for name,value in manifest["source_files"].items()):
        raise RuntimeError("Corrected native sources no longer match the registered protocol")
    return ORIGINAL_LAUNCH(base,key,identity,attempt)


ORIGINAL_LAUNCH = c.launch


def supervise():
    c.CASES, c.WORKER, c.SLOTS, c.MAX_D6 = NATIVE, WORKER, 5, 2
    c.RESERVE_GIB = 5.0
    c.PEAK_GIB = {"B6":1.65,"D6":3.7}
    c.launch = dispatch
    # Give the first fresh D6 trial the first sufficiently large free lane.
    identities=c.tasks()
    c.tasks=lambda:dict(sorted(identities.items(),key=lambda t:
        (t[1][1], 0 if t[1][0]=="D6" and t[1][2]=="full" else 1)))
    c.read = lambda p,default=None: read(BASE/"native_status.json" if p==BASE/"status.json" else p,default)
    def route(path,value):
        if path != BASE/"status.json":
            save(path,value)
            return
        save(BASE/"native_status.json",value)
        merged = combine(value)
        print(f"All trials {merged['completed']}/45 verified, {merged['failed']} failed, "
              f"{len(merged['active'])} active; elapsed {merged['elapsed_s']/3600:.2f} h, "
              f"total ~{merged['estimated_total_s']/3600:.2f} h, remaining ~{merged['remaining_s']/3600:.2f} h.",flush=True)
    c.save=route
    if not (BASE/"pool_origin.json").exists():
        save(BASE/"pool_origin.json",dict(started_epoch_s=time.time()))
    c.supervise(BASE)
    while True:
        state=combine(read(BASE/"native_status.json"))
        if state["completed"]+state["failed"] == 45:
            if state["failed"]:
                raise RuntimeError(state["failures"])
            return
        print(f"Fresh native pool complete; total verified {state['completed']}/45; "
              f"remaining ~{state['remaining_s']/3600:.2f} h.",flush=True)
        time.sleep(15)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--enable",nargs="+",choices=NATIVE)
    args=p.parse_args()
    BASE.mkdir(parents=True,exist_ok=True)
    if args.enable:
        register()
        c.enable(BASE,args.enable)
        return
    with c.locked(BASE/"controller.lock"):
        if read(BASE/"enabled_cases.json"):
            register()
        supervise()


if __name__=="__main__":
    main()
