"""Run the frozen E6 computation while releasing completed SCIP windows."""
import os
from pathlib import Path
import runpy
import sys


if __name__ == "__main__":
    if "--case" not in sys.argv or sys.argv[sys.argv.index("--case")+1] != "E6":
        raise SystemExit("This resource-lifetime wrapper is specific to E6.")
    for env in ("OMP_NUM_THREADS","MKL_NUM_THREADS","OPENBLAS_NUM_THREADS","NUMEXPR_NUM_THREADS"):
        os.environ[env]="1"
    os.environ["CUDA_VISIBLE_DEVICES"]=""
    import trial  # Initialize the frozen model and physical-validator import paths.
    from window_lifetime import managed_windows
    with managed_windows():
        runpy.run_path(str(Path(__file__).with_name("worker.py")),run_name="__main__")
