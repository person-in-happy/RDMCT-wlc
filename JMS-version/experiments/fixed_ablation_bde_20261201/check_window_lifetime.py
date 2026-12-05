"""Confirm completed SCIP Model objects are collectible with real cut callbacks."""
import argparse
import contextlib
import csv
import gc
import json
import os
from pathlib import Path
import weakref

import psutil
import large_primary as lp
from large_endpoints import make_config
from window_lifetime import ManagedWindow


def check(released, count, out):
    cfg=make_config(50,"mixed")
    _, meta=lp.build_primary(cfg,4)
    blocks=lp.flexible_blocks(lp.make_packing(cfg),meta["plan"])
    base=ManagedWindow if released else lp.ScipWindow
    refs=[]
    class Probe(base):
        def _optimize(self, model, *args):
            refs.append(weakref.ref(model))
            return super()._optimize(model,*args)
    model=Probe(cfg,blocks)
    proc=psutil.Process()
    rows=[]
    for i in range(count):
        with (out/f"{released}_{i}.log").open("w",encoding="utf8") as stream,contextlib.redirect_stdout(stream):
            starts, rec=model.solve(meta["starts"],0,560,100,1.5,"full",1)
        lp.physical(cfg,blocks,starts)
        gc.collect()
        rows.append(dict(test=i+1,live_scips=sum(ref() is not None for ref in refs), rss=proc.memory_info().rss,
                         private=proc.memory_info().private,callbacks=rec["calls"],upper=model.finish(starts)))
    target=out/("managed.json" if released else "original.json")
    target.write_text(json.dumps(rows,indent=2),encoding="utf8")
    print(target, rows[-1],flush=True)
    if released and any(r["live_scips"] for r in rows):
        raise ValueError("Completed window still owns its solver")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--managed",action="store_true")
    parser.add_argument("--count",type=int,default=5)
    parser.add_argument("--out",type=Path,required=True)
    a=parser.parse_args()
    a.out.mkdir(parents=True,exist_ok=True)
    check(a.managed,a.count,a.out)
