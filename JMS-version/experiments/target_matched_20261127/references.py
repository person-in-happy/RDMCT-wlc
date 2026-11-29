"""Release reference targets only from completed, replayed long-budget RL-DMCT cases."""
import argparse
from contextlib import contextmanager
import copy
from functools import lru_cache
import importlib.metadata
import json
import math
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
LEX = HERE.parent / "lex_campaign_20261127"
sys.path.insert(0, str(LEX))
import inputs as long_inputs
import runner as long_runner
from campaign_audit import audit_endpoint

OUTPUT = JMS / "results/target_matched_20261127"
ORIGINAL = JMS / "results/lex_campaign_20261127"
ARCHIVE_MANIFEST_SHA256 = "0b2f9003bd29e1ed25efc82b19415396d05a1dafb8f428be7b0046f63ad8996d"
SEEDS = (1, 2, 3)
CASES = tuple(long_runner.BUDGETS)
raw = long_runner.read
sha = long_runner.sha


def reference_root(case, seed, output=OUTPUT):
    if case not in CASES or seed not in SEEDS:
        raise ValueError(f"Unknown long-budget reference {case}, seed {seed}")
    if seed == 1:
        return ORIGINAL
    return Path(output).resolve() / "references" / f"{case}__s{seed}"


def archived_manifest():
    path = ORIGINAL / "manifest.json"
    if sha(path) != ARCHIVE_MANIFEST_SHA256:
        raise ValueError("The registered original long-budget manifest has changed")
    return raw(path)


@contextmanager
def seeded_input(seed):
    # The immutable controller imports inputs.case_spec during initialization.
    # Its isolated workers read the resulting spec.json and run the original
    # solver.py unchanged. No module or result in the source campaign is edited.
    original = long_inputs.case_spec
    long_inputs.case_spec = lambda key: dict(original(key), seed=seed, training_seed=1)
    try:
        yield
    finally:
        long_inputs.case_spec = original


def run_reference(case, seed, *, output=OUTPUT, retry_failed=False):
    root = reference_root(case, seed, output)
    if seed == 1:
        raise ValueError("Seed 1 already has its own frozen campaign; read its final result")
    archived = archived_manifest()
    if ({k: sha(LEX / k) for k in archived["scripts"]} != archived["scripts"]
            or long_runner.dependencies() != archived["dependencies"]
            or any(importlib.metadata.version(k) != v for k, v in archived["software"].items())):
        raise ValueError("A frozen reference solver, policy, dependency or software version has changed")
    # One complete case per output/lock lets the enclosing campaign arbitrate
    # heavy workers across reference seeds and comparator methods.
    with long_runner.controller_lock(root / "reference_identity.lock") as locked:
        if not locked:
            raise RuntimeError(f"Reference identity is currently being initialized at {root}; retry")
        path = root / "reference_identity.json"
        identity = dict(case=case, solver_seed=seed, training_seed=1,
                        source_campaign_manifest_sha256=ARCHIVE_MANIFEST_SHA256,
                        adapter_sha256=sha(Path(__file__)), input_sha256=archived["inputs"][case],
                        budget_A_total_seconds=list(long_runner.BUDGETS[case]))
        if path.exists() and raw(path) != identity:
            raise ValueError("Mismatched reference registration; preserve the existing run directory")
        if not path.exists():
            long_runner.save(path, identity)
    with seeded_input(seed):
        return long_runner.controller(root, [case], 1, retry_failed=retry_failed)


def _artifacts(folder, pointers):
    files = []
    for pointer in sorted(set(pointers)):
        path = (folder / pointer).resolve()
        if path.name != "endpoint.json" or not path.is_relative_to((folder / "artifacts").resolve()):
            raise ValueError(f"Reference endpoint outside its registered cell: {pointer}")
        files.append(path)
        for name in raw(path)["hashes"]:
            if name not in {"schedule.json.gz", "assignment.json.gz"}:
                raise ValueError(f"Unexpected reference artifact: {name}")
            files.append(path.with_name(name))
    return files


def read_reference(case, seed, *, output=OUTPUT):
    """Return a ready frozen target/time row or None while the original algorithm is pending."""
    root = reference_root(case, seed, output)
    folder = root / case
    casefile = folder / "case.json"
    if not casefile.is_file():
        return None
    state = raw(casefile)
    if state["state"] == "failed":
        raise RuntimeError(f"Failed long-budget reference {case}, seed {seed}: {state['stages']}")
    if state["state"] != "completed":
        return None
    pointers = [state["final_endpoint"]]
    pointers += [s["endpoint"] for s in state["stages"].values() if s.get("endpoint")]
    files = [root / "manifest.json", ORIGINAL / "manifest.json", casefile, folder / "spec.json",
             *_artifacts(folder, pointers)]
    if seed != 1:
        files.append(root / "reference_identity.json")
    stamps = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in files)
    return copy.deepcopy(_validate(root, case, seed, stamps))


@lru_cache(maxsize=30)
def _validate(root, case, seed, stamps):
    folder = root / case
    manifest_file, specfile, casefile = root / "manifest.json", folder / "spec.json", folder / "case.json"
    archived, manifest = archived_manifest(), raw(manifest_file)
    same = ("scripts", "dependencies", "software", "input_program_sources")
    if any(manifest[k] != archived[k] for k in same):
        raise ValueError("The completed reference did not use the original long-budget algorithm")
    expected = long_inputs.case_spec(case)
    if seed != 1:
        expected.update(seed=seed, training_seed=1)
        registration = raw(root / "reference_identity.json")
        if registration != dict(case=case, solver_seed=seed, training_seed=1,
                                source_campaign_manifest_sha256=ARCHIVE_MANIFEST_SHA256,
                                adapter_sha256=sha(Path(__file__)), input_sha256=expected["input_sha256"],
                                budget_A_total_seconds=list(long_runner.BUDGETS[case])):
            raise ValueError("Reference registration differs from its solver, instance or budget")
    if (raw(specfile) != expected or manifest["inputs"][case] != expected["input_sha256"]
            or manifest["case_preparation_sha256"][case] != expected["preparation_sha256"]
            or manifest["proof_sources"][case] != expected["proof_sources"]):
        raise ValueError("Reference seed, training weights, warm start or bound certificates differ")
    state = raw(casefile)
    stage_names = list(state["stages"])
    if (state["key"] != case or state["active"] or state["state"] != "completed"
            or stage_names != list(long_runner.STAGES[:len(stage_names)]) or len(stage_names) < 2):
        raise ValueError("Reference does not contain a finished, consecutive lexicographic phase history")
    cap_a, cap_total = long_runner.BUDGETS[case]
    if (manifest["budgets_A_total_seconds"][case] != [cap_a, cap_total]
            or state["budgets"] != dict(latest_A_handoff_s=cap_a, case_wall_s=cap_total)):
        raise ValueError("Reference was not run with this case's original wall allowances")
    elapsed = state["elapsed_seconds"]
    if (not (0 < elapsed <= cap_total + .02)
            or not math.isclose(sum(s["elapsed_seconds"] for s in state["stages"].values()), elapsed, abs_tol=.02)
            or state["stages"]["A"]["elapsed_seconds"] > cap_a + .02):
        raise ValueError("The long-run time and its phase ledger disagree")
    if stage_names[-1] != "B3" and not state["stages"][stage_names[-1]]["certified_global"]:
        raise ValueError("Secondary search stopped early without its registered global certificate")
    best = audit_endpoint(folder, state["final_endpoint"], case)
    for stage, row in state["stages"].items():
        if not row["endpoint"]:
            continue
        meta = long_runner.load_endpoint(folder, row["endpoint"])
        rec = meta["record"]
        if rec["stage"] != stage or rec["target_gap"] != 0 or rec["stall_nodes"] != -1:
            raise ValueError("Incompatible native phase or stopping rule in reference")
        physical = audit_endpoint(folder, row["endpoint"], case)
        if (stage != "A" and physical["cmax"] > state["primary_cap"] + long_runner.EPS
                or best["cmax"] > physical["cmax"] + long_runner.EPS
                or (abs(best["cmax"] - physical["cmax"]) <= 1e-6
                    and best["secondary"] > physical["secondary"] + 2e-4)):
            raise ValueError("Returned reference violates the protected makespan or misses a better phase endpoint")
    endpoint = folder / state["final_endpoint"]
    meta = long_runner.load_endpoint(folder, state["final_endpoint"])
    return dict(status="ready", case=case, seed=seed, training_seed=1,
                f_A=best["cmax"], f_B=best["secondary"], elapsed_seconds=elapsed,
                fA_R=best["cmax"], T_R=elapsed, source="long_budget_RL_DMCT_final_raw_event_endpoint",
                primary_handoff_cap=state["primary_cap"], registered_latest_handoff_seconds=cap_a,
                registered_total_budget_seconds=cap_total, physical_checks=best["physical_checks"],
                stage_summary={k: {t: v[t] for t in ("elapsed_seconds", "stop_reason", "certified_global")}
                               for k, v in state["stages"].items()},
                endpoint=str(endpoint), schedule_path=str(endpoint.with_name("schedule.json.gz")),
                endpoint_sha256=sha(endpoint), schedule_sha256=best["schedule_sha256"],
                assignment_sha256=meta["hashes"].get("assignment.json.gz"),
                input_sha256=expected["input_sha256"], spec_sha256=sha(specfile),
                case_sha256=sha(casefile), manifest_sha256=sha(manifest_file),
                solver_sha256=manifest["scripts"]["solver.py"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("run", "status"))
    parser.add_argument("--seed", type=int, choices=SEEDS, required=True)
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.action == "run":
        raise SystemExit(run_reference(args.case, args.seed, output=args.output, retry_failed=args.retry_failed))
    row = read_reference(args.case, args.seed, output=args.output)
    print(json.dumps(row or dict(status="pending", case=args.case, seed=args.seed), ensure_ascii=False))
