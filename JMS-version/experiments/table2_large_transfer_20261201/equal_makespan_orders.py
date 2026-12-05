"""Compare fixed orders of all replayed archives tied at the smallest transferred makespan."""
import msvcrt
from pathlib import Path
import time
import historical_transfer as h


def run():
    root = h.OUT / "equal_makespan_orders"
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / "runner.lock").open("a+b")
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print("The transfer check is active.")
        return
    signature = dict(runner=h.sha(Path(__file__).read_bytes()), parent_protocol=h.sha((h.OUT/"protocol.json").read_bytes()),
                     inventory=h.sha((h.OUT/"inventory.json").read_bytes()), serial_threads=1, seconds=h.B_SECONDS)
    manifest=root/"protocol.json"
    if manifest.exists() and h.read(manifest)!=signature and any(root.rglob("gap_*.json")):
        raise ValueError("Changed input or solver protocol.")
    h.save(manifest,signature)
    inv = h.read(h.OUT / "inventory.json")
    top = {r["case"]:r["best"] for r in inv["cases"] if r["best"] and r["best"]["audit"]["f_A"]<r["main_f_A"]}
    candidates=[r for r in inv["files"] if r["case"] in top and r["disposition"]=="replayed"
                and abs(r["f_A"]-top[r["case"]]["audit"]["f_A"])<1e-5]
    total=len(candidates)*len(h.GAPS)
    rows=[]
    durations=[]
    begin=time.monotonic()
    def progress(stage):
        elapsed=time.monotonic()-begin
        left=(total-len(rows))*(sum(durations)/len(durations) if durations else h.B_SECONDS)
        h.save(root/"status.json",dict(stage=stage,completed=len(rows),failed=0,total=total,elapsed_s=elapsed,
                                       estimated_remaining_s=left,estimated_total_s=left+elapsed,
                                       basis="mean observed solve times or serial 90s per solve allowance"))
        print(f"{stage}: {len(rows)}/{total}; failed 0; elapsed {elapsed:.1f}s, ETA {left:.1f}s",flush=True)
    for r in candidates:
        case=r["case"]
        cfg=h.CONFIG[case]
        parent,key,_=h.extract(h.ROOT/r["source"],cfg)
        if key != r["source_sha256"]:
            raise ValueError("Frozen source digest differs from inventory")
        folder=root/case/key[:16]
        parent_hash=h.archive(folder,parent)
        for gb in h.GAPS:
            endpoint=folder/f"gap_{gb}.json"
            progress(f"{case} {key[:8]} / {gb}")
            if key==top[case]["source_sha256"]:
                rec=h.read(h.OUT/case/endpoint.name)
                chosen=h.restore(h.OUT/case, rec["schedule_sha256"])
                h.archive(folder,chosen)
            elif endpoint.exists():
                rec=h.read(endpoint)
                chosen=h.restore(folder,rec["schedule_sha256"])
            else:
                pair=h.budget_call(folder,f"fixed_{gb}",h.B_SECONDS,lambda t:h.fixed_secondary(parent,gb,t))
                if pair is None:
                    pair=parent,dict(lower=0.,stop_reason="interruption consumed allowance",wall_seconds=h.B_SECONDS)
                chosen,meta=pair
                audited=h.audit_schedule(chosen,cfg)
                rec=dict(case=case, g_B=gb, parent_sha256=parent_hash, schedule_sha256=h.archive(folder,chosen),
                         f_A=audited["f_A"], f_B=audited["f_B"], fixed_B_lower=meta["lower"],
                         fixed_B_gap=h.gap(audited["f_B"],meta["lower"]),stop=meta["stop_reason"],
                         audit=audited,structure=h.audit_structure(parent,chosen),detail=meta)
            if rec["parent_sha256"]!=parent_hash:
                raise ValueError("Endpoint parent differs from physical handoff")
            h.audit_schedule(chosen,cfg)
            h.audit_structure(parent,chosen)
            rec.update(source=r["source"],source_sha256=key,initial_f_B=r["f_B"])
            h.save(endpoint,rec)
            rows.append({k:v for k,v in rec.items() if k not in ("detail","audit","structure")})
            durations.append(rec["detail"]["wall_seconds"])
    h.save(root/"summary.json",dict(endpoints=rows))
    progress("complete")


if __name__=="__main__":
    run()
