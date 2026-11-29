"""Prepare the archived makespan-first RL-DMCT starts, with full-domain native certificates."""
import argparse
from pathlib import Path
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUTPUT = JMS / "results" / HERE.name
LEGACY = HERE.parent / "table4_warm16_20261128"
sys.path.insert(0, str(LEGACY))
import warm_inputs
from runner import BUDGETS

CASES = tuple(BUDGETS)


def archive_spec(case, output=OUTPUT):
    with patch.object(warm_inputs, "CASES", CASES):
        return warm_inputs.warm_spec(case, output)


def prepare(case, output=OUTPUT):
    with patch.object(warm_inputs, "CASES", CASES):
        return warm_inputs.prepare(case, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    for name in CASES:
        spec = prepare(name, args.output)
        print(name, spec["start_score"]["cmax"], spec["start_score"]["secondary"],
              spec["initial_certificate"]["original_rows"], flush=True)
