"""Verify one completed case ahead of the serial reader using its identical audit and receipt format."""
import argparse
from datetime import datetime, timezone
import gzip
import json
import msvcrt
import time

import psutil

from verify_table2_large_rows import BASE, OUT, Config, check, digest, inventory, packed, read, sources, write


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("case")
    case = p.parse_args().case
    dest = OUT/"slices"/case
    dest.mkdir(parents=True,exist_ok=True)
    lock = (dest/"worker.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        return
    manifest = sources()
    if read(OUT/"sources.json") != manifest:
        raise ValueError("The independent worker does not match the active audit source")
    contract = digest(packed([manifest,digest((BASE/"protocol.json").read_bytes())]))
    _,_,all_work = inventory(BASE)
    work = {key:item for key,item in all_work.items() if item[0].name == case}
    if not work:
        raise ValueError(f"No completed grid matches {case}")
    started = time.monotonic()
    elapsed = []
    for i,(key,(folder,n,recipe)) in enumerate(work.items()):
        marker = OUT/"receipts"/(key+".json")
        if marker.exists():
            continue
        # The serial reader works in protocol order. Do not start new work
        # after it has already reached this case.
        if read(OUT/"status.json")["next_case"] == case:
            print("The serial reader has reached this case.",flush=True)
            return
        if psutil.virtual_memory().available < 5*1024**3:
            print("Insufficient free memory for an additional audit.",flush=True)
            return
        estimate = (sum(elapsed)/len(elapsed) if elapsed else 14.1*(n/50)**2)*(len(work)-i)
        status = dict(completed=i, expected=len(work), failures=0,elapsed_s=time.monotonic()-started,
                      remaining_s=estimate, estimate_basis="Current same-case audits or 50-mixed pilot scaled by size squared")
        write(dest/"status.json",packed(status))
        print(f"{case}: {i}/{len(work)} | elapsed {status['elapsed_s']:.0f}s | ETA {estimate:.0f}s",flush=True)
        begin = time.monotonic()
        raw = gzip.decompress((folder/"schedules"/(key+".json.gz")).read_bytes())
        if digest(raw) != key:
            raise ValueError(f"Changed input {key}")
        result, assignment = check(json.loads(raw),Config(**read(folder/"config.json")))
        encoded = gzip.compress(packed(dict(default=0,nonzero=assignment)),compresslevel=3,mtime=0)
        write(OUT/"assignments"/(key+".json.gz"),encoded)
        peak = getattr(psutil.Process().memory_info(),"peak_wset",None)
        result.update(valid=True,contract=contract,schedule_sha256=key,assignment_sha256=digest(encoded),
                      n=n,recipe=recipe,elapsed_s=time.monotonic()-begin,process_peak_rss_bytes=peak,
                      created_utc=datetime.now(timezone.utc).isoformat())
        write(marker,packed(result))
        elapsed.append(result["elapsed_s"])
    write(dest/"status.json",packed(dict(completed=len(work),expected=len(work),elapsed_s=time.monotonic()-started,
                                        failures=0,remaining_s=0)))
    print(f"{case}: all {len(work)} endpoints verified",flush=True)


if __name__ == "__main__":
    main()
