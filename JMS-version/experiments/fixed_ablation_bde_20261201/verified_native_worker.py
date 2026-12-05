"""Fresh B3/B6/D6 trial with verified native selector dispatch and frontier-clock replay."""
import argparse
import msvcrt
import os
from pathlib import Path
import sys
from unittest.mock import patch


if __name__=="__main__":
    for env in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS"):
        os.environ[env]="1"
    os.environ["CUDA_VISIBLE_DEVICES"]=""
    from trial import ARMS, JMS, Trial
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from worker import execute
    import native_primary
    import verified_primary
    import large_endpoints
    from recover_timing import fixed_solver
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base",type=Path,required=True)
    p.add_argument("--case",choices=("B3","B6","D6"),required=True)
    p.add_argument("--seed",type=int,choices=(1,2,3),required=True)
    p.add_argument("--arm",choices=ARMS,required=True)
    p.add_argument("--stage-a",type=float,default=3000.)
    p.add_argument("--stage-b",type=float,default=600.)
    a=p.parse_args()
    base=a.base.resolve()
    formal=base in {(JMS/"results/fixed_ablation_bde_r2_20261201").resolve(),(JMS/"results/fixed_cut_b3_r2_20261201").resolve()}
    if formal and (a.stage_a,a.stage_b)!=(3000.,600.):
        p.error("Use an isolated --base for a pilot")
    if base.name in ("fixed_ablation_bde_20261201","fixed_cut_b3_20261201"):
        p.error("The original records remain archived; use the fresh run directory.")
    folder=base/"cells"/f"{a.case}__s{a.seed}__{a.arm}"
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/"worker.lock").open("a+b") as lock:
        lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        if not (folder/"result.json").exists():
            trial=Trial(base,a.case,a.seed,a.arm,a.stage_a,a.stage_b)
            with patch.object(native_primary,"run",verified_primary.run), patch.object(
                    large_endpoints,"fixed_secondary",lambda data,gap,seconds:fixed_solver(trial,data,gap,seconds)):
                execute(trial)
