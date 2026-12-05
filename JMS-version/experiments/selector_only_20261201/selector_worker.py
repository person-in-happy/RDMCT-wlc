"""Run the registered full progressive search with SCIP's built-in cut selectors."""
import argparse
from pathlib import Path
import sys
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
FROZEN = HERE.parent / "table4_spbs_300s_20261129"
sys.path.insert(0, str(FROZEN))
import full_worker
import prepare


def run_stage(folder, token):
    import solver  # Initialize the frozen model's Python paths.
    import component

    attempt = folder / "attempts" / token
    plan = prepare.read(attempt / "plan.json")

    def default_selector(model, method, policy, seed, training_seed):
        # A new SCIP instance already contains the native cut selection plugins.
        # No Python selector or learned-policy callback is installed.
        meta = dict(selector="SCIP_default", method=method, seed=seed, training_seed=training_seed,
                    stage=plan["stage"], custom_plugin_installed=False)
        if plan["stage"] != "A":
            raise ValueError("The frozen run only installs the learned selector in phase A")
        prepare.store(attempt / "selection.json", meta)
        return None, meta

    with patch.object(component, "policy_on_cpu", default_selector):
        with full_worker.file_retries(full_worker.ref, full_worker.ref.runner):
            return full_worker.worker(folder, token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=prepare.CASES)
    parser.add_argument("--seed", type=int, choices=prepare.SEEDS)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", nargs=2)
    args = parser.parse_args()
    if args.worker:
        return run_stage(Path(args.worker[0]), args.worker[1])
    if not all((args.case, args.seed, args.output)):
        parser.error("--case, --seed and --output are required")

    original_specification = full_worker.specification
    def specification(case, seed, output):
        return dict(original_specification(case, seed, output), selector_ablation="SCIP_default",
                    selector_worker_sha256=prepare.digest(Path(__file__)))

    # Reuse the native deadline supervisor. Its recorded worker path is also the
    # command it launches separately for each recoverable search stage.
    with patch.object(full_worker, "__file__", str(Path(__file__).resolve())), \
         patch.object(full_worker, "specification", specification):
        return full_worker.run(args.case, args.seed, args.output.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
