"""Solve and validate one RL-DMCT run starting from the registered historical schedule."""
import argparse
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from archive_inputs import CASES, OUTPUT, warm_inputs
import warm_reference
from reference_driver import file_retries
from runner import BUDGETS


@contextmanager
def settings(case):
    large = case.startswith("n16_")
    handoff, total = (300, 600) if large else BUDGETS[case]
    with ExitStack() as scope:
        scope.enter_context(patch.object(warm_inputs, "CASES", CASES))
        scope.enter_context(patch.multiple(warm_reference, KEYS=CASES, A_CAP=handoff, TOTAL_CAP=total,
                              NODES=100 if large else -1, PATIENCE=120 if large else total*2,
                              __file__=str(Path(__file__).resolve())))
        scope.enter_context(file_retries(warm_reference, warm_reference.runner))
        yield


def read_reference(case, seed, output=OUTPUT):
    with settings(case):
        ref = warm_reference.read_reference(case, seed, output)
    if ref is not None:
        ref["protocol"] = "archive_RL_only_16_stagnation" if case.startswith("n16_") else "archive_RL_only_small"
    return ref


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker",nargs=2)
    parser.add_argument("--case",choices=CASES)
    parser.add_argument("--seed",type=int,choices=(1,2,3))
    parser.add_argument("--output",type=Path,default=OUTPUT)
    args = parser.parse_args()
    if args.worker:
        folder, token = args.worker
        with settings(Path(folder).name):
            raise SystemExit(warm_reference.worker(Path(folder),token))
    if not args.case or not args.seed:
        parser.error("--case and --seed are required")
    with settings(args.case):
        raise SystemExit(warm_reference.run(args.case,args.seed,args.output.resolve()))
