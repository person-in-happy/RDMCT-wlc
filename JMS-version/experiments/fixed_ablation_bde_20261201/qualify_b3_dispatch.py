"""Measure actual SCIP cut-selector invocation on the formal B3/s1 matrix with and without the old observer."""
import argparse
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

HERE=Path(__file__).resolve().parent
JMS=HERE.parents[1]
OLD=JMS/"results/fixed_cut_b3_20261201"
OUT=JMS/"results/fixed_cut_b3_b6_r2_20261201"/"dispatch_qualification"
GROUPS=("full_blocked","full","hem","scip")


def write(path,value):
    part=path.with_suffix(".tmp")
    part.write_text(json.dumps(value,indent=2,ensure_ascii=False),encoding="utf8")
    part.replace(path)


def qualify(label):
    import pyscipopt
    from pyscipopt.scip import Cutsel
    from b3_inputs import get_input
    from native_primary import capacity,native,policy,strengthen
    from trial import metrics,read
    arm=label.split("_")[0]
    folder=OUT/label
    folder.mkdir(parents=True,exist_ok=True)
    ref=read(OLD/"inputs/s1/raw/schedule.json.gz")
    cfg=native.Config(**ref["config"])
    ctx=SimpleNamespace(case="B3",seed=1,cfg=cfg,base=OLD)
    raw,_,_,_=get_input(ctx,False)
    _,values,_,_=get_input(ctx,True)
    cap=math.ceil(metrics(raw)["cmax"]-1e-7)
    dims=capacity(cfg,cap)
    x=native.model.Integrated(replace(cfg,max_pairs=dims["pairs"],max_cycles=dims["cycles"]))
    m=x.model
    manifest=JMS/"results/fixed_cut_b3_b6_20261201/matrix_reconstruction/B3_s1/matrix.json"
    expected=read(manifest)["arms"][arm]["lp_sha256"]
    try:
        native.quadratic.cell.scip_settings(m,dict(n="4",seed=1,seconds=45.,gap=0.),folder)
        m.setRealParam("limits/memory",1800.)
        m.setRealParam("numerics/feastol",1e-6)
        strengthen(x,dims,raw,cap)
        m.addCons(x.cmax>=397.-1e-7,name="published_global_lower")
        m.setObjective(x.cmax,"minimize")
        if not m.addSol(native.quadratic.cell.attach(x,values)):
            raise ValueError("SPBS warm was rejected")
        agent,_=policy(m,arm,1)
        class Count(Cutsel):
            calls=0
            def cutselselect(self,cuts,forcedcuts,root,maxnselectedcuts):
                self.calls+=1
                return dict(cuts=cuts,nselectedcuts=0,result=pyscipopt.SCIP_RESULT.DIDNOTRUN)
        observer=None
        if label.endswith("_blocked"):
            observer=Count()
            m.includeCutsel(observer,"observe_cut_rounds","Count and defer to configured strategy",2000001)
        lp=folder/"model.lp"
        m.writeProblem(str(lp),verbose=False)
        digest=hashlib.sha256(lp.read_bytes()).hexdigest()
        if digest!=expected:
            raise ValueError(f"B3 diagnostic matrix differs from original: {digest}/{expected}")
        lp.unlink()
        m.setLongintParam("limits/nodes",1)
        m.optimize()
        path=folder/"native_statistics.json"
        m.writeStatisticsJson(str(path))
        stats=read(path)["cutsel"]["plugins"]
        actual={k:{q:row[q] for q in ("calls","root_calls","selected","forced","filtered")} for k,row in stats.items()}
        measured=agent._callback_calls if agent is not None else None
        if label=="full_blocked":
            ok=observer.calls>0 and measured==0 and actual["manuscript_cutsel"]["calls"]==0
        elif agent is not None:
            ok=measured>0 and actual["manuscript_cutsel"]["calls"]>0
        else:
            ok=sum(row["calls"] for row in actual.values())>0
        receipt=dict(qualification=label,replicate=1,instance="B3",lp_sha256=digest,
                     scip_version=[m.getMajorVersion(),m.getMinorVersion(),m.getTechVersion()],
                     pyscipopt_version=pyscipopt.__version__,py_observer_calls=observer.calls if observer else None,
                     py_learned_calls=measured,actual_native_plugins=actual,seed=1,SCIP_limit_s=45.,node_limit=1,
                     actual_s=m.getSolvingTime(),nodes=m.getNTotalNodes(),approved=ok,
                     statistics_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        write(folder/"receipt.json",receipt)
        print(label,measured,actual,flush=True)
        if not ok:
            raise ValueError(f"Qualification failed: {label}")
    finally:
        m.freeProb()


def main():
    from campaign import locked
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cell",choices=GROUPS)
    args=parser.parse_args()
    if args.cell:
        folder=OUT/args.cell
        folder.mkdir(parents=True,exist_ok=True)
        with locked(folder/"worker.lock",blocking=True):
            prior=folder/"receipt.json"
            if not prior.exists() or not json.loads(prior.read_bytes())["approved"]:
                qualify(args.cell)
        return
    OUT.mkdir(parents=True,exist_ok=True)
    with locked(OUT/"qualification.lock"):
        supervise()


def supervise():
    import psutil
    start=time.time()
    active={}
    env=dict(os.environ,PYTHONHASHSEED="0",OMP_NUM_THREADS="1",MKL_NUM_THREADS="1",OPENBLAS_NUM_THREADS="1",CUDA_VISIBLE_DEVICES="")
    while True:
        owners={}
        for process in psutil.process_iter(["cmdline"],ad_value=None):
            argv=process.info["cmdline"] or []
            if str(Path(__file__).resolve()) in argv and "--cell" in argv:
                label=argv[argv.index("--cell")+1]
                if label in GROUPS:
                    owners[label]=process.pid
        for label,process in list(active.items()):
            code=process.poll()
            if code is not None:
                if code:
                    raise RuntimeError(f"{label} failed: {OUT/label/'qualification.log'}")
                del active[label]
        done=[s for s in GROUPS if (OUT/s/"receipt.json").exists() and json.loads((OUT/s/"receipt.json").read_bytes())["approved"]]
        for label in GROUPS:
            if (label not in done and label not in active and label not in owners
                    and len(set(active)|set(owners))<2 and psutil.virtual_memory().available/1024**3>=6):
                folder=OUT/label
                folder.mkdir(exist_ok=True)
                with (folder/"qualification.log").open("ab") as log:
                    active[label]=subprocess.Popen([sys.executable,"-B","-u","-X","utf8",str(Path(__file__).resolve()),"--cell",label],
                                                   env=env,cwd=JMS,stdout=log,stderr=subprocess.STDOUT)
        elapsed=time.time()-start
        eta=math.ceil((len(GROUPS)-len(done))/2)*50
        write(OUT/"status.json",dict(complete=done,active=sorted(set(active)|set(owners)),elapsed_s=elapsed,estimated_total_s=elapsed+eta,
                                     remaining_s=eta,basis="2 concurrent qualified native single-root calls, each at most 45 s plus model assembly"))
        print(f"{len(done)}/4 complete, elapsed {elapsed:.0f}s, total ~{elapsed+eta:.0f}s remaining ~{eta:.0f}s",flush=True)
        if len(done)==len(GROUPS) and not active:
            return
        time.sleep(3)


if __name__=="__main__":
    main()
