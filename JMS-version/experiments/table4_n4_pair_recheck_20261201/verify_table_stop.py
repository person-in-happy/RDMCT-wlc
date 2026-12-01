"""Register the same full references for the unmodified Table 4 worker and audit its endpoints."""
import argparse
from pathlib import Path
from statistics import mean
import sys

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / "table4_spbs_300s_20261129"
sys.path.insert(0, str(SOURCE))
import prepare

CASE = "n4_h3"
SEEDS = (1, 2, 3)
TOL = 1.001e-6


def prepare_seed(output, seed):
    output = Path(output).resolve()
    if seed not in SEEDS:
        raise ValueError(seed)
    branch = output / "table_stop"
    spec = prepare.prepared_spec(CASE, seed, output)
    name = f"{CASE}__s{seed}"
    old, new = (root / "inputs" / name for root in (output, branch))
    target = output / "targets" / f"{name}.json"
    ref = prepare.read(target)
    if (ref["status"] != "ready" or ref["case"] != CASE or ref["seed"] != seed
            or ref["input_sha256"] != spec["input_sha256"] or ref["preparation_seconds"] != spec["preparation_seconds"]
            or not Path(ref["endpoint"]).resolve().is_relative_to(output / "references" / name)
            or prepare.digest(Path(ref["endpoint"])) != ref["endpoint_sha256"]):
        raise ValueError("Missing or inconsistent new full-method endpoint.")
    for filename in ("preparation.json", "schedule.json"):
        prepare.copy_exact(old / filename, new / filename)
    cert = dict(spec["initial_certificate"], source=(new / "schedule.json").relative_to(prepare.JMS).as_posix())
    for filename in ("record.json", "assignment.json.gz"):
        relative = Path(cert["record"]).with_name(filename)
        prepare.copy_exact(output / relative, branch / relative)
    prepare.put_immutable(new / "certificate.json", cert)
    prepare.put_immutable(new / "spec.json", dict(spec, start_schedule=cert["source"], initial_certificate=cert,
                          preparation=(new / "preparation.json").relative_to(prepare.JMS).as_posix()))
    prepare.prepared_spec(CASE, seed, branch)
    prepare.copy_exact(target, branch / "targets" / target.name)
    return branch


def check_control_stop(rec, ref):
    history = rec["stage_history"]
    if len(history) != 1 or history[0]["stage"] != "A" or history[0]["stop"] != rec["stop"]:
        raise ValueError("Unexpected makespan-only phase history.")
    step = history[0]
    key = step["stop"]
    if key == "100_stalling_nodes":
        ok = step["native_status"] == "stallnodelimit" and step["nodes"] >= 100
    elif key == "no_verified_improvement_300s":
        ok = rec["charged_s"] >= step["last_improved_s"] + 300. - .05
    elif key == "paired_wall_limit":
        ok = abs(rec["charged_s"] - ref["T_R"]) < .05
    else:
        ok = (key in ("objective_gap", "native_gap", "verified_input_gap", "global_bound_met", "optimal")
              and rec["f_A"] - step["lb_A"] <= max(TOL, .0001 * step["lb_A"] + TOL))
    if not ok or rec["f_A"] > rec["start_f_A"] + TOL:
        raise ValueError(f"Unsubstantiated Table 4 stopping reason: {step}")


def audit_policy_logs(output):
    protocol = prepare.read(output / "protocol.json")
    sources = protocol["policy_sources"]
    if set(sources) != {"pointer_net.py", "pointer_net_end_token.py"} or any(
            prepare.digest(prepare.JMS.parent / path) != digest for path, digest in sources.items()):
        raise ValueError("Corrected policy source hashes disagree with the campaign manifest.")
    expected = {f"{CASE}__s{seed}" for seed in SEEDS}
    if set(p.name for p in (output / "references").iterdir() if p.is_dir()) != expected:
        raise ValueError("Unexpected case/seed in the four-wafer reference campaign.")
    arms = {f"{CASE}__fa_only__s{seed}" for seed in SEEDS}
    for folder in (output / "cells", output / "table_stop" / "cells"):
        if set(p.name for p in folder.iterdir() if p.is_dir()) != arms:
            raise ValueError(f"Unexpected algorithm or case/seed in {folder}")
    rows = []
    for campaign, root in (("archived", prepare.OUTPUT), ("corrected", output)):
        for seed in SEEDS:
            tag = f"{CASE}__s{seed}"
            attempts = root / "references" / tag / CASE / "attempts"
            full_logs = [plan.with_name("worker.log") for plan in sorted(attempts.glob("*/plan.json"))
                         if prepare.read(plan)["stage"] == "A"]
            regular = (root / "launches" / f"{CASE}__fa_only__s{seed}" / "console.log" if campaign == "archived"
                       else root / "launches" / f"{CASE}__table_stop__s{seed}.log")
            logs = {"full": full_logs, "fa_only_table": [regular]}
            if campaign == "corrected":
                logs["fa_only_first_hit"] = [root / "launches" / f"{CASE}__fa_only__s{seed}.log"]
            for method, paths in logs.items():
                initial_hit = (method == "fa_only_first_hit" and
                               prepare.read(root / "cells" / f"{CASE}__fa_only__s{seed}" / "result.json")["stop"]
                               == "initial_hit")
                if not paths or not all(path.is_file() and path.stat().st_size for path in paths):
                    raise ValueError(f"Missing {campaign} {seed} {method} policy log.")
                contents = [path.read_bytes() for path in paths]
                callbacks = sum(content.count(b"| len cuts:") for content in contents)
                fallbacks = sum(content.count(b"learned cut selector failed") for content in contents)
                if ((callbacks == 0) != initial_hit or fallbacks > callbacks
                        or (campaign == "corrected" and fallbacks)):
                    raise ValueError(f"Invalid policy use: {campaign}, {seed}, {method}, "
                                     f"{callbacks} logged candidate callbacks, {fallbacks} failures.")
                rows.append(dict(campaign=campaign, seed=seed, method=method, candidate_callbacks=callbacks,
                                 selector_fallbacks=fallbacks, initial_hit=initial_hit,
                                 logs={p.relative_to(root).as_posix():prepare.digest(p) for p in paths}))
    counts = []
    for campaign, method in sorted({(r["campaign"], r["method"]) for r in rows}):
        selected = [r for r in rows if (r["campaign"],r["method"]) == (campaign,method)]
        counts.append(dict(campaign=campaign,method=method,
                           candidate_callbacks=sum(r["candidate_callbacks"] for r in selected),
                           selector_fallbacks=sum(r["selector_fallbacks"] for r in selected)))
    prepare.store(output / "table_stop" / "policy_callbacks.json", dict(
                  policy_sources=sources,case=CASE,seeds=list(SEEDS),manifest_sha256=prepare.digest(output/"protocol.json"),
                  candidate_count_source="One 'len cuts:' line per logged candidate-selection callback.",
                  rows=rows, totals=counts))


def verify(output):
    import report
    from verify_pair import check_full, write_csv

    protocol = report.checked_protocol(prepare.OUTPUT, 300)
    rows = []
    for seed in SEEDS:
        branch = prepare_seed(output, seed)
        ref_file = branch / "targets" / f"{CASE}__s{seed}.json"
        ref = prepare.read(ref_file)
        full_spec = prepare.prepared_spec(CASE, seed, output)
        check_full(output, seed, ref, full_spec)
        session = report.audit.NativeSession(full_spec["config"])
        try:
            for method in ("full", "fa_only"):
                spec = full_spec if method == "full" else prepare.prepared_spec(CASE, seed, branch)
                row = report.endpoint(branch, CASE, seed, method, spec, ref_file, ref, protocol, session)
                if method == "fa_only":
                    check_control_stop(prepare.read(branch / row["endpoint"]), ref)
                native = prepare.read(branch / row["certificate"])
                if (not native["full_original_domain"] or not native["valid"] or native["checked_original_rows"] <= 0
                        or prepare.digest((branch / row["certificate"]).with_name("assignment.json.gz"))
                        != native["assignment_sha256"]):
                    raise ValueError(f"Missing original-domain certificate for {method}, seed {seed}.")
                row.update(reference_fA=ref["fA_R"], reference_sha256=prepare.digest(ref_file),
                           endpoint_sha256=prepare.digest(branch / row["endpoint"]),
                           certificate_sha256=prepare.digest(branch / row["certificate"]),
                           initial_meets_reference=row["initial_f_A"] <= ref["fA_R"] + TOL,
                           final_meets_reference=row["f_A"] <= ref["fA_R"] + TOL)
                rows.append(row)
                print(f"Verified {len(rows)}/6: {method} seed {seed}, {row['stop']}, {row['f_A']:.6f} s", flush=True)
        finally:
            session.close()
    summary = []
    for method in ("full", "fa_only"):
        item = dict(case=CASE, method=method)
        for field in ("f_A", "f_B", "charged_s"):
            value = mean(r[field] for r in rows if r["method"] == method)
            item.update({f"mean_{field}": value, f"table_{field}": f"{value:.2f}"})
        summary.append(item)
    write_csv(branch / "by_seed.csv", rows)
    write_csv(branch / "summary.csv", summary)
    audit_policy_logs(output)
    prepare.store(branch / "validation.json", dict(complete=True, verified=len(rows), expected=6,
                  source_control_sha256=protocol["worker_sha256"]["controls.py"],
                  verification_sha256=prepare.digest(Path(__file__)), means=summary,
                  files={name: prepare.digest(branch / name)
                         for name in ("by_seed.csv", "summary.csv", "policy_callbacks.json")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--seed", type=int, choices=SEEDS)
    args = parser.parse_args()
    if args.prepare:
        if args.seed is None:
            parser.error("--prepare requires --seed")
        prepare_seed(args.output, args.seed)
    else:
        verify(args.output.resolve())
