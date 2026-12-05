"""Resume the original supervisor after an authenticated E6 memory-recycle receipt."""
import argparse
import hashlib
from pathlib import Path
import time

import campaign as c


class CompletedWindowRecycle(Exception):
    pass


original_check = c.check_endpoint


def audited_check(base, key, identity):
    if original_check(base,key,identity):
        return True
    if identity[0] != "E6":
        return False
    registry = base / "workers.json"
    tracked = c.read(registry,{})
    worker = tracked.get(key)
    if worker is None or c.running(worker["pid"],worker["birth_s"]):
        return False
    ledger = base/"verified_recycles.json"
    verified = c.read(ledger,{})
    for path in sorted((c.cell(base,key)/"planned_recycles").glob("*.json")):
        marker = c.read(path)
        signature = hashlib.sha256(path.read_bytes()).hexdigest()
        if signature in verified:
            continue
        if (marker.get("registered_pid",marker.get("supervisor_worker_pid")) != worker["pid"]
                or abs(marker.get("registered_birth_s",marker.get("supervisor_worker_birth_s"))-worker["birth_s"])>.05):
            continue
        receipt = (c.JMS / marker.get("receipt_path",marker.get("window_receipt"))).resolve()
        if (not receipt.is_relative_to(c.cell(base,key)/"A_windows")
                or hashlib.sha256(receipt.read_bytes()).hexdigest()!=marker.get("receipt_sha256",marker.get("window_sha256"))):
            raise ValueError(f"Invalid completed-window evidence for {key}: {receipt}")
        verified[signature]=dict(key=key,pid=worker["pid"],evidence=path.relative_to(base).as_posix(),
                                 charged_s=marker["charged_s"],verified_epoch_s=time.time())
        c.save(ledger,verified)
        del tracked[key]
        c.save(registry,tracked)
        raise CompletedWindowRecycle(key)
    return False


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base",type=Path,default=c.OUTPUT)
    args=parser.parse_args()
    base=args.base.resolve()
    c.check_endpoint=audited_check
    with c.locked(base/"controller.lock"):
        while True:
            try:
                c.supervise(base)
                return
            except CompletedWindowRecycle as exc:
                print(f"Verified complete E6 window before planned memory recycle: {exc}. "
                      "Reattaching other live workers; the original budget clock stays with each cell.", flush=True)


if __name__=="__main__":
    main()
