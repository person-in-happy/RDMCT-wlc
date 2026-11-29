"""Publish only completed reference/control pairs under the first-certified-makespan protocol."""

import argparse
import csv
import io
import json
import math
from pathlib import Path
import statistics
import sys
from uuid import uuid4

from references import CASES, SEEDS, HERE, JMS, OUTPUT, long_inputs, read_reference, sha
from campaign_audit import read

sys.path.insert(0, str(HERE.parent / "table4_comparators_20261127"))
from native_audit import NativeSession, verify_cell
from publish import check_point

REV = JMS / "revisions/20261127_target_matched"
TABLE4 = ("fa_only", "fb_only", "nsga2", "lex_scip")
TABLE5 = ("no_rerank", "no_spbs", "hem", "scip_default")
TABLE5_CASE = "n4_h10"
TABLE5_OUTPUT = "table5_original_matched_20261127"
NAMES = {
    "fa_only": r"仅优化$f_A$",
    "fb_only": r"仅优化$f_B$",
    "nsga2": "NSGA-II",
    "lex_scip": "顺序SCIP",
    "no_rerank": "关闭重排",
    "no_spbs": "移除SPBS",
    "hem": "HEM选割",
    "scip_default": "SCIP默认选割",
}
EPS = 1e-6 + 1e-9


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf8")
    if path.exists() and path.read_bytes() == payload:
        return
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    tmp.write_bytes(payload)
    tmp.replace(path)


def csv_text(rows, columns):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return "\ufeff" + stream.getvalue()


def same(a, b, tol=1e-8):
    return math.isclose(float(a), float(b), abs_tol=tol, rel_tol=0.0)


def cell(out, reference, method, spec, session, *, control_input_sha256=None):
    case, seed = reference["case"], reference["seed"]
    folder = out / "cells" / f"{case}__{method}__s{seed}"
    summary = folder / "result.json"
    if not summary.is_file():
        return None
    result = read(summary)
    cited = result["reference"]
    if (
        (result["case"], result["method"], result["seed"]) != (case, method, seed)
        or result["input_sha256"] != (control_input_sha256 or reference["input_sha256"])
        or result["input_sha256"] != spec["input_sha256"]
        or cited.get("input_sha256") != reference["input_sha256"]
        or cited["endpoint_sha256"] != reference["endpoint_sha256"]
        or not (same(cited["fA_R"], reference["fA_R"]) and same(cited["T_R"], reference["T_R"]))
    ):
        raise ValueError(f"Incorrect case, input, seed or long-budget reference at {summary}")
    endpoint = (folder / result["endpoint"]).resolve()
    if (
        not endpoint.is_relative_to(folder.resolve())
        or endpoint.name != "endpoint.json"
        or sha(endpoint) != result["endpoint_sha256"]
    ):
        raise ValueError(f"Incorrect endpoint pointer or hash at {summary}")
    meta = read(endpoint)
    if (
        meta.get("key") != folder.name
        or meta["record"].get("method") != method
        or not meta["record"].get("valid")
    ):
        raise ValueError(f"Incorrect endpoint case, method or feasibility flag at {summary}")
    for name, digest in meta["hashes"].items():
        if name not in {"schedule.json.gz", "assignment.json.gz"} or sha(endpoint.with_name(name)) != digest:
            raise ValueError(f"Invalid endpoint artifact at {endpoint}: {name}")
    if "schedule.json.gz" not in meta["hashes"]:
        raise ValueError(f"Missing terminal schedule at {endpoint}")
    record = meta["record"]
    schedule = endpoint.with_name("schedule.json.gz")
    schedule_data = read(schedule)
    observed = check_point(schedule_data, result["metrics"], spec)
    if any(not same(observed[k], record["metrics"][k], 2e-4) for k in ("cmax", "secondary")):
        raise ValueError(f"Endpoint metrics differ from the physical schedule at {summary}")
    hit, reason = result["target_hit"], result["stop_reason"]
    reached = observed["cmax"] <= reference["fA_R"] + EPS
    reported = result["hit_time_seconds"]
    limit, elapsed = reference["T_R"], float(result["elapsed_seconds"])
    exhausted = result.get("natural_exhausted_search_seconds")
    if (
        type(hit) is not bool
        or hit != reached
        or not math.isfinite(elapsed)
        or not 0 <= elapsed <= limit + 0.025
    ):
        raise ValueError(f"Contradictory target or runtime at {summary}")
    if hit:
        if (
            reason not in {"initial_hit", "target_hit"}
            or reported is None
            or not 0 <= reported <= limit + 1e-8
            or not same(reported, elapsed, 0.025)
            or not record["target_hit"]
            or not same(record["hit_time_seconds"], reported)
        ):
            raise ValueError(f"Hit without an in-budget first certified time at {summary}")
        certified = record.get("native_validation") or {}
        if certified.get("valid") is not True or certified.get("checked_original_rows", 0) <= 0:
            raise ValueError(f"The first-hit checkpoint has no contemporaneous native witness at {summary}")
    elif (
        reason != "time_limit"
        or reported is not None
        or (not same(limit, elapsed, 0.025) and exhausted is None)
    ):
        raise ValueError(f"Unhit target without an observed common cutoff at {summary}")
    if exhausted is not None and (hit or not 0 <= exhausted <= limit or not math.isfinite(exhausted)):
        raise ValueError(f"Invalid natural-exhaustion time at {summary}")
    native = verify_cell(out, case, method, seed, schedule, observed, spec=spec, session=session)
    horizon_example = None
    if method == "fb_only" and case == "n2_h3" and seed == 2 and same(observed["cmax"], spec["config"]["horizon"]):
        products = {j["name"] for j in schedule_data["jobs"] if j["product"]}
        events = schedule_data["events"]
        returns = sorted(e["end"] for e in events if e["kind"] == "origin_put" and e["job"] in products)
        if (len(returns) != 2 or not same(returns[-1], observed["cmax"])
                or record["tie_rule"] != "first verified incumbent at equal optimized objective"):
            raise ValueError(f"Return events or single-objective tie rule disagree at {summary}")
        horizon_example = dict(first=min(e["start"] for e in events), returns=returns)
    return dict(
        case=case,
        seed=seed,
        method=method,
        fA_R=reference["fA_R"],
        fB_R=reference["f_B"],
        T_R=limit,
        target_hit=hit,
        hit_time_seconds=reported,
        censor_at_seconds=None if hit else limit,
        elapsed_seconds=elapsed,
        stop_reason=reason,
        actual_elapsed_seconds=result.get("actual_elapsed_seconds", elapsed),
        evaluation_seconds=result.get("evaluation_seconds", elapsed),
        natural_exhausted_search_seconds=exhausted,
        f_A=observed["cmax"],
        f_B=observed["secondary"],
        physical_checks=observed["physical_checks"],
        native_rows=native["checked_original_rows"],
        native_record=native["record"],
        reference_endpoint_sha256=reference["endpoint_sha256"],
        endpoint_sha256=sha(endpoint),
        schedule_sha256=native["source_schedule_sha256"],
        input_sha256=result["input_sha256"],
        horizon_example=horizon_example,
    )


def fmt(x, digits=2):
    if x is None:
        return "—"
    return f"{x:.{digits}f}".rstrip("0").rstrip(".") if digits else f"{x:.0f}"


def mean(rows, key):
    return statistics.fmean(x[key] for x in rows) if rows else None


def original_ablation(folder):
    """Read the independent front-first Model D replay and its pinned schedules."""
    snap = folder / "publication.json"
    if not snap.is_file():
        return [], []
    report = read(snap)
    if (report["protocol_id"], report["case"], report["H"], report["horizon"]) != (
        "table5_original_front_first_n4_h10_10000", TABLE5_CASE, 10, 10000
    ):
        raise ValueError(f"Unexpected ablation model at {snap}")
    refs, rows = report["refs"], report["rows"]
    for entry in [*refs, *rows]:
        if entry["case"] != TABLE5_CASE or entry["seed"] not in SEEDS:
            raise ValueError(f"Unexpected ablation case or seed at {snap}")
        for field, digest in (("endpoint", "endpoint_sha256"), ("schedule_path", "schedule_sha256")):
            path = (folder / entry[field]).resolve()
            if not path.is_relative_to(folder.resolve()) or sha(path) != entry[digest]:
                raise ValueError(f"Invalid original ablation file or digest: {path}")
    by_seed = {r["seed"]: r for r in refs}
    pairs = {(r["seed"], r["method"]) for r in rows}
    if len(by_seed) != len(refs) or len(pairs) != len(rows):
        raise ValueError("Duplicate archived case, seed or method in the ablation publication")
    for r in rows:
        ref = by_seed[r["seed"]]
        if (r["method"] not in TABLE5 or not same(r["fA_R"], ref["fA_R"])
                or not same(r["fB_R"], ref["f_B"]) or not same(r["T_R"], ref["T_R"])
                or r["reference_endpoint_sha256"] != ref["endpoint_sha256"]
                or r["physical_checks"] <= 0 or r["native_rows"] <= 0):
            raise ValueError("Table 5 ablation has no matching Model D reference or replay")
        hit = r["target_hit"]
        if type(hit) is not bool or hit != (r["f_A"] <= ref["fA_R"] + EPS):
            raise ValueError("Table 5 termination contradicts the physical return time")
        if hit:
            t = r["hit_time_seconds"]
            if (r["stop_reason"] not in ("initial_hit", "target_hit") or t is None
                    or not 0 <= t <= ref["T_R"] + 1e-8 or not same(t, r["elapsed_seconds"], .025)):
                raise ValueError("Unverified time to target in table 5")
        elif (r["hit_time_seconds"] is not None or r["stop_reason"] != "time_limit"
              or not same(r["censor_at_seconds"], ref["T_R"], .025)):
            raise ValueError("Unverified cutoff in table 5")
    return refs, rows


def aggregate(rows, case, method):
    group = [r for r in rows if r["case"] == case and r["method"] == method]
    reached = [r for r in group if r["target_hit"]]
    censored = [r for r in group if not r["target_hit"]]
    summary = dict(
        case=case,
        method=method,
        completed=len(group),
        hit=len(reached),
        censored=len(censored),
        seeds=",".join(str(r["seed"]) for r in group),
    )
    for members, prefix in [(reached, "hit"), (censored, "censored")]:
        for k in ("f_A", "f_B", "elapsed_seconds"):
            field = "censor_at_seconds" if prefix == "censored" and k == "elapsed_seconds" else k
            summary[f"{prefix}_{k}"] = mean(members, field)
    early = [r for r in censored if r["natural_exhausted_search_seconds"] is not None]
    summary["early_exhausted"] = len(early)
    summary["early_search_seconds"] = mean(early, "natural_exhausted_search_seconds")
    return summary


def archive_solutions(out):
    path = out / "historical_solutions.json"
    if not path.is_file():
        return {}
    catalog = read(path)
    points = {}
    for key in (*CASES, TABLE5_CASE):
        entry = catalog["cases"][key]["best_within_primary_tolerance"]
        source = (JMS / entry["schedule"]).resolve()
        if (not source.is_relative_to(JMS.resolve()) or sha(source) != entry["sha256"]
                or entry["checks"] <= 0 or not all(math.isfinite(entry[k]) for k in ("f_A", "f_B"))):
            raise ValueError(f"Historical schedule or evidence changed for {key}: {source}")
        if key == TABLE5_CASE and (entry["priority_turns"] or entry["end_with_resets"] > 10000):
            raise ValueError("Table 5 historical witness requires the original unloading rule and horizon")
        points[key] = entry
    return points


def table(number, refs, groups, historical):
    four = number == 4
    methods, cases = (TABLE4, CASES) if four else (TABLE5, (TABLE5_CASE,))
    selected = [r for r in groups if r["method"] in methods and r["completed"] > 0]
    coverage = sum(r["completed"] for r in selected)
    matrix = {(r["case"], r["seed"]): r for r in refs}
    lines = [r"\setlength{\tabcolsep}{3pt}", r"\renewcommand{\arraystretch}{1.05}"]
    lines += [
        r"\begin{tabular*}{\linewidth}{@{\extracolsep{\fill}}lc c c c@{}}\toprule",
        r"\multicolumn{5}{@{}l}{A. 各种子完整算法的 $f_A^R$、$f_B^R$、$T_R$ 与已知可行排程}\\",
        r"片数，$H$ & 种子1 & 种子2 & 种子3 & 历史排程 $(f_A,f_B)$\\\midrule",
    ]
    for case in cases:
        n, h = case[1:].split("_h")
        triplets = []
        for seed in SEEDS:
            ref = matrix.get((case, seed))
            triplets.append(" / ".join(fmt(ref[k]) for k in ("fA_R", "f_B", "T_R")) if ref else "—")
        witness = historical.get(case)
        point = f"({fmt(witness['f_A'])}, {fmt(witness['f_B'], 3)})" if witness else "—"
        lines.append(" & ".join([f"{n}，{h}", *triplets, point]) + r"\\")
    lines += [r"\bottomrule\end{tabular*}\par\smallskip"]
    lines += [r"\begin{tabular*}{\linewidth}{@{\extracolsep{\fill}}ll c rrr rrr r@{}}\toprule"]
    lines += [r"\multicolumn{10}{@{}l}{B. 对照首次达到参考工期或到达截止时的排程} \\"]
    lines += [
        r" & & & \multicolumn{3}{c}{首次命中} & \multicolumn{4}{c}{到时未命中}\\",
        r"\cmidrule(lr){4-6}\cmidrule(l){7-10}",
        r"片数，$H$ & 方法 & 命中/完成 & $f_A$ & $f_B$ & 命中用时 & $f_A$ & $f_B$ & 截止时点 & 穷尽数/实耗\\\midrule",
    ]
    for r in selected:
        n, h = r["case"][1:].split("_h")
        cells = [f"{n}，{h}", NAMES[r["method"]], f"{r['hit']}/{r['completed']}"]
        cells += [
            fmt(r[f"{mode}_{key}"])
            for mode in ("hit", "censored")
            for key in ("f_A", "f_B", "elapsed_seconds")
        ]
        cells += [f"{r['early_exhausted']}/{fmt(r['early_search_seconds'])}" if r["early_exhausted"] else "—"]
        lines += [" & ".join(cells) + r"\\"]
    if not selected:
        lines += [r"\multicolumn{10}{c}{尚无完成核验的配对对照} \\"]
    possible = len(methods) * len(cases) * len(SEEDS)
    lines += [
        r"\bottomrule\end{tabular*}\par\smallskip",
        r"\begin{minipage}{\linewidth}\footnotesize",
        f"已核验{coverage}/{possible}个对照。分母为各方法已完成的配对种子数。"
        "两组分别报告算术均值，未命中的首次命中时间在截止时点右删失。"
        "末列给出提前穷尽搜索域的次数及这些运行的实际搜索用时均值。"
        r"$f_A$及用时取秒，$f_B$取等效秒。",
    ]
    lines += [
        "A栏空缺表示完整算法尚无已核验的最终排程，B栏仅列已有配对的配置与方法。"
        r"完整算法的$T_R$包括其工艺优化阶段。"
        "历史排程列列出在本配置设备规则下回放通过的可行解，按工期优先选取，同工期取最低工艺分。"
        "该列只列排程指标，首次命中用时取自本次运行记录。"
    ]
    lines += [r"\end{minipage}"]
    return "\n".join(lines) + "\n"


def findings(rows, methods, refs):
    group = [r for r in rows if r["method"] in methods]
    context = ""
    reference = next((r for r in refs if (r["case"], r["seed"]) == ("n4_h3", 1)), None)
    if methods == TABLE4 and reference and reference["fA_R"] > 397.000002:
        context = (
            f"4片、$H=3$的种子1给出的参考工期为{fmt(reference['fA_R'])}~s，"
            f"比同一实例已证实可达的397~s长{fmt(reference['fA_R']-397)}~s。"
            "因此，命中该种子的参照只说明在规定时间内达到这一运行的工期。"
        )
    if not group:
        return context + "对照尚无已核验的终止排程。\n"
    n_hit = sum(r["target_hit"] for r in group)
    pairs = {(r["case"], r["seed"]) for r in group}
    joint = set.intersection(*[{(r["case"], r["seed"]) for r in group if r["method"] == m} for m in methods])
    result = f"已核验的{len(group)}次对照涉及{len(pairs)}个配置与种子组合，其中{n_hit}次达到对应的参考工期"
    misses = len(group) - n_hit
    result += f"，另有{misses}次截至该种子的完整算法实耗仍未命中。" if misses else "。"
    if joint:
        counts = [sum(r["target_hit"] for r in group if r["method"] == m and (r["case"],r["seed"]) in joint)
                  for m in methods]
        names = "、".join(NAMES[m] for m in methods)
        numbers = "、".join(str(n) for n in counts)
        result += f"在四种对照均已核验的{len(joint)}个配对组合中，{names}的命中次数依次为{numbers}。"
    example = next((r for r in group if (r["case"], r["seed"], r["method"]) == ("n2_h3", 1, "fa_only")), None)
    if example and example["target_hit"] and same(example["f_B"], example["fB_R"], 1e-6):
        result += (f"例如，2片、$H=3$的种子1仅优化$f_A$，在{fmt(example['hit_time_seconds'])}~s"
                   f"取得工期{fmt(example['f_A'])}~s、工艺目标{fmt(example['f_B'])}等效秒，达到完整算法的目标对。")
    late = next((r for r in group if r.get("horizon_example")), None)
    if late:
        evidence = late["horizon_example"]
        early, last = evidence["returns"]
        result += (f"2片、$H=3$仅优化$f_B$时，种子2的首个设备动作在{fmt(evidence['first'])}~s开始，"
                   f"两片产品在{fmt(early)}和{fmt(last)}~s回到装载端口，后者恰为模型时间上界。"
                   f"该排程的工艺得分为{fmt(late['f_B'])}等效秒，首次搬运前的空等不计入腔内驻留，"
                   "同分时算法保留首次取得的可行排程。")
        earlier = next((r for r in group if (r["case"], r["seed"], r["method"]) == ("n2_h3", 1, "fb_only")), None)
        if earlier and same(earlier["f_B"], late["f_B"]):
            result += f"种子1取得同一工艺得分时，末片在{fmt(earlier['f_A'])}~s回片。"
    return result + context + "\n"


def publish(output=OUTPUT, paper_dir=REV, *, require_complete=False, ablation_output=None):
    out = Path(output).resolve()
    refs, rows, groups = [], [], []
    for case in CASES:
        spec = long_inputs.case_spec(case)
        session = NativeSession(spec["config"])
        methods = TABLE4
        try:
            for seed in SEEDS:
                ref = read_reference(case, seed, output=out)
                if ref is None:
                    if any(
                        (out / "cells" / f"{case}__{m}__s{seed}" / "result.json").exists() for m in methods
                    ):
                        raise ValueError(f"Published a control before its reference: {case}, seed {seed}")
                    continue
                refs.append(ref)
                for method in methods:
                    row = cell(out, ref, method, spec, session)
                    if row is not None:
                        rows.append(row)
        finally:
            session.close()
        groups.extend(aggregate(rows, case, m) for m in methods)
    additional_refs, additional_rows = original_ablation(
        Path(ablation_output).resolve() if ablation_output else out.parent/TABLE5_OUTPUT
    )
    table4_ref_count = len(refs)
    table4_count = len(rows)
    refs.extend(additional_refs)
    rows.extend(additional_rows)
    groups.extend(aggregate(rows, TABLE5_CASE, m) for m in TABLE5)
    complete = (table4_ref_count, len(additional_refs), table4_count, len(additional_rows)) == (15, 3, 60, 12)
    if require_complete and not complete:
        raise ValueError(f"Expected 18 references and 72 comparisons; observed {len(refs)} and {len(rows)}")
    historical = archive_solutions(out)
    tex = {f"table{i}.tex": table(i, refs, groups, historical) for i in (4, 5)}
    tex.update(
        {f"table{i}_findings.tex": findings(rows, methods, refs) for i, methods in [(4, TABLE4), (5, TABLE5)]}
    )
    for name, content in tex.items():
        write(out / name, content)
        if paper_dir:
            write(Path(paper_dir) / name, content)
    ref_keys = "case seed fA_R f_B T_R endpoint_sha256 input_sha256".split()
    row_keys = (
        "case seed method fA_R fB_R T_R target_hit hit_time_seconds censor_at_seconds elapsed_seconds "
        "actual_elapsed_seconds evaluation_seconds natural_exhausted_search_seconds "
        "stop_reason f_A f_B physical_checks native_rows native_record reference_endpoint_sha256 "
        "endpoint_sha256 schedule_sha256 input_sha256"
    ).split()
    write(out / "references.csv", csv_text(refs, ref_keys))
    write(out / "by_seed.csv", csv_text(rows, row_keys))
    write(out / "summary.csv", csv_text(groups, list(groups[0])))
    summary = dict(
        complete=complete,
        references=len(refs),
        table4_references=table4_ref_count,
        table5_references=len(additional_refs),
        table4_pairs=sum(x["method"] in TABLE4 for x in rows),
        table5_pairs=sum(x["method"] in TABLE5 for x in rows),
        reference_and_pair_totals=[18, 60, 12],
        table_inputs={f: sha(out / f) for f in tex},
    )
    write(out / "publication.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, default=OUTPUT)
    p.add_argument("--paper-dir", type=Path, default=REV)
    p.add_argument("--ablation-output", type=Path)
    p.add_argument("--require-complete", action="store_true")
    a = p.parse_args()
    print(json.dumps(publish(a.output, a.paper_dir, require_complete=a.require_complete,
                             ablation_output=a.ablation_output), ensure_ascii=False))
