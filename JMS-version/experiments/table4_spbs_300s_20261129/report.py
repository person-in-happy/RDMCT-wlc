"""Audit the 300-second Table 4 endpoints and compare matched seeds with the 120-second run."""
import argparse
import csv
import importlib.util
import json
import math
from pathlib import Path
import statistics
import time

from prepare import HERE, JMS, OUTPUT, PREVIOUS, digest, prepared_spec, store

old_module = importlib.util.spec_from_file_location("previous_table4_report", HERE.parent / PREVIOUS.name / "report.py")
audit = importlib.util.module_from_spec(old_module)
old_module.loader.exec_module(audit)
CASES, METHODS = audit.CASES, audit.NAMES
SEEDS = (1, 2, 3)
EPS = 1.001e-6
FIELDS = ("f_A", "f_B", "charged_s", "paired_cap_s")


def checked_protocol(folder, window):
    p = audit.read(folder / "protocol.json")
    if (set(p["cases"]) != set(CASES) or set(p["methods"]) != set(METHODS)
            or p["seeds"] != list(SEEDS) or p["wall_patience_seconds"] != window
            or p["relative_gap_A"] != .0001 or p["relative_gap_B"] != .01
            or p["stall_nodes"] != 100 or p["scip_threads"] != 1 or p["blas_threads"] != 1):
        raise ValueError(f"Unexpected registered protocol at {folder}")
    if window == 300:
        if p["paired_with"] != PREVIOUS.name or any(digest(HERE / f) != h for f, h in p["worker_sha256"].items()):
            raise ValueError("Changed 300-second protocol or worker")
    return p


def baseline():
    checked_protocol(PREVIOUS, 120)
    proof = audit.read(PREVIOUS / "validation.json")
    path = PREVIOUS / "by_seed.csv"
    if not proof["complete"] or proof["verified"] != 75 or digest(path) != proof["files"]["by_seed.csv"]:
        raise ValueError("The archived 120-second comparison lacks its original validation")
    with path.open(encoding="utf-8-sig", newline="") as inp:
        records = list(csv.DictReader(inp))
    rows = {(r["case"], int(r["seed"]), r["method"]): r for r in records}
    if len(rows) != len(records) or set(rows) != {(c, s, m) for c in CASES for s in SEEDS for m in METHODS}:
        raise ValueError("Incomplete or duplicate 120-second endpoints")
    return rows


def endpoint(out, case, seed, method, spec, ref_file, ref, protocol, session):
    full = method == "full"
    path = ref_file if full else out / "cells" / f"{case}__{method}__s{seed}" / "result.json"
    r = ref if full else audit.read(path)
    if (r["case"] != case or int(r["seed"]) != seed or (not full and r["method"] != method)
            or r.get("input_sha256", r.get("source_sha256")) != spec["input_sha256"]
            or r.get("patience_seconds", r.get("patience_s")) != 300 or r["stall_nodes"] != 100
            or r.get("gap_A", r.get("relative_gap_A")) != .0001 or r.get("gap_B", r.get("relative_gap_B")) != .01):
        raise ValueError(f"Input, seed or stopping rule differs at {path}")
    if full:
        used = limit = r["T_R"]
        prep = r["preparation_seconds"]
        stage = r["stage_summary"]
        stop = " | ".join(f"{k}={v['stop_reason']}" for k, v in stage.items())
        if (r["start_schedule"] != spec["start_schedule"] or r["initial_certificate"] != spec["initial_certificate"]
                or digest(Path(r["endpoint"])) != r["endpoint_sha256"]):
            raise ValueError(f"Changed RL-DMCT evidence at {path}")
        case_folder = Path(r["endpoint"]).parents[2]
        run_spec = audit.read(case_folder / "spec.json")
        if run_spec["patience_seconds"] != 300 or run_spec["input_sha256"] != spec["input_sha256"]:
            raise ValueError(f"Reference worker used a different window or input at {case_folder}")
        for phase, data in stage.items():
            witness = audit.read(case_folder / data["endpoint"])
            evidence = witness["record"]
            if (witness["stage"] != phase or evidence["patience_seconds"] != 300 or evidence["stall_nodes"] != 100
                    or evidence["target_gap"] != (.0001 if phase == "A" else .01)):
                raise ValueError(f"Incorrect stopping settings at {path}, stage {phase}")
    else:
        used, limit, prep = r["charged_s"], r["limit_s"], r["common_preparation_s"]
        stage, stop = r["stage_history"], r["stop"]
        if r["reference_sha256"] != digest(ref_file) or r["program_sha256"] != protocol["worker_sha256"]["controls.py"]:
            raise ValueError(f"Unmatched reference or comparator program at {path}")
    if (not stage or "120s" in str(stage) or not all(math.isfinite(x) for x in (used, limit, prep))
            or abs(limit-ref["T_R"]) > 1e-5 or abs(prep-spec["preparation_seconds"]) > 1e-6
            or not prep-.005 <= used <= limit+.005):
        raise ValueError(f"Invalid elapsed time, stop or preparation charge at {path}")
    schedule = JMS / (r.get("schedule_path") or r["schedule"])
    if digest(schedule) != r["schedule_sha256"]:
        raise ValueError(f"Changed schedule at {path}")
    physical = audit.audit_schedule(audit.read(schedule), case)
    if any(not math.isfinite(r[k]) or abs(r[k]-physical[key]) > 2e-4 for k,key in (("f_A","cmax"),("f_B","secondary"))):
        raise ValueError(f"Objective replay differs at {path}")
    native = audit.verify_cell(out, case, method, seed, schedule, physical, spec=spec, session=session)
    if not native["valid"] or native["checked_original_rows"] <= 0:
        raise ValueError(f"Original-row verification failed at {path}")
    initial = spec["initial_certificate"]["metrics"]
    return dict(case=case, seed=seed, method=method, f_A=physical["cmax"], f_B=physical["secondary"],
                charged_s=used, paired_cap_s=limit, common_preparation_s=prep,
                control_process_cumulative_s=r.get("actual_cumulative_wall_s",""),
                initial_f_A=initial["cmax"], initial_f_B=initial["secondary"], patience_s=300, stop=stop,
                stage_details=json.dumps(stage,ensure_ascii=False), original_rows=native["checked_original_rows"],
                physical_checks=physical["physical_checks"], input_sha256=spec["input_sha256"],
                schedule_sha256=r["schedule_sha256"], endpoint=path.relative_to(out).as_posix(),
                certificate=native["record"])


def paired(new, old):
    if (new["input_sha256"] != old["input_sha256"] or
            any(abs(float(old[k])-new[k]) > EPS for k in ("initial_f_A","initial_f_B","common_preparation_s"))):
        raise ValueError(f"Different starting schedule or preparation charge for {old['endpoint']}")
    result = {k:new[k] for k in ("case","seed","method","input_sha256","common_preparation_s")}
    for field in FIELDS:
        before = float(old[field])
        result.update({f"{field}_120":before,f"{field}_300":new[field],f"delta_{field}":new[field]-before})
    for field in ("stop", "stage_details", "schedule_sha256", "endpoint", "certificate"):
        result[f"{field}_120"] = old[field]
        result[f"{field}_300"] = new[field]
    return result


def group(rows):
    groups = []
    for case in CASES:
        for method in METHODS:
            data = [r for r in rows if (r["case"],r["method"]) == (case,method)]
            if sorted(r["seed"] for r in data) != list(SEEDS):
                raise ValueError(f"Incomplete comparison at {case}/{method}")
            summary = dict(case=case,method=method,seeds=3)
            for field in FIELDS:
                values = [r[f"{field}_300"] for r in data]
                summary[f"mean_{field}"] = statistics.mean(values)
                summary[f"sd_{field}"] = statistics.stdev(values)
                summary[f"mean_{field}_120"] = statistics.mean(r[f"{field}_120"] for r in data)
                summary[f"mean_delta_{field}"] = statistics.mean(r[f"delta_{field}"] for r in data)
            groups.append(summary)
    return groups


def markdown(groups, pairs):
    text = ["# 表 4　无改善窗口从 120 秒延长到 300 秒", "",
            "五种算法逐种子复用同一份经验证的 SPBS 初解。每种算法各有 15 次运行。两轮都将共同的准备时间计入用时，对照预算分别取该轮同种子 RL-DMCT 的实际用时。16 片实例仍在总计 300 秒前交接，整例上限为 600 秒。", ""]
    for title, fields, delta in [("300 秒窗口下的平均工期（秒） / 平均工艺目标（等效秒）",("f_A","f_B"),False),
                                 ("相对 120 秒窗口的平均变化量，负值表示降低",("f_A","f_B"),True),
                                 ("平均计入用时（秒），120 秒窗口 → 300 秒窗口",("charged_s_120","charged_s"),False)]:
        text += [f"## {title}", "", "| 片数 | 清洁阈值 | " + " | ".join(METHODS.values())+" |",
                 "|---:|---:|"+"---:|"*len(METHODS)]
        for case in CASES:
            n,h=case[1:].split("_h")
            row=[n,h]
            prefix="mean_delta_" if delta else "mean_"
            for g in (v for v in groups if v["case"]==case):
                values=[g[prefix+f] for f in fields]
                row.append((" → " if fields[0]=="charged_s_120" else " / ").join(f"{v:+.2f}" if delta and abs(v)>=.005 else f"{(0. if abs(v)<.005 else v):.2f}" for v in values))
            text.append("| "+" | ".join(row)+" |")
        text.append("")
    text += ["## 逐种子比较", "",
             "下表分别统计两项目标的降低、持平和升高次数。每列的分母为该算法的 15 对，绝对差不超过 0.000001001 时计为持平。", "",
             "| 算法 | 工期降低 / 持平 / 升高 | 工艺目标降低 / 持平 / 升高 |","|---|---:|---:|"]
    for method,label in METHODS.items():
        data=[r for r in pairs if r["method"]==method]
        counts=[]
        for field in ("delta_f_A","delta_f_B"):
            lo=sum(r[field]<-EPS for r in data); hi=sum(r[field]>EPS for r in data)
            counts.append(f"{lo} / {len(data)-lo-hi} / {hi}")
        text.append("| "+" | ".join([label,*counts])+" |")
    text += ["", "两个窗口分别从相同初解独立启动。300 秒指该阶段自最近一次经核验改善起允许等待的时间。间隙、100 个停滞节点、阶段上限或同种子整例预算均可能先触发。逐种子 CSV 给出了各轮实际触发的原因、各阶段记录及配对预算。", "",
             "[75 组配对明细](paired_120_vs_300.csv) · [本轮端点及原模型核验位置](by_seed.csv) · [三种子均值与样本标准差](summary.csv) · [15 份共用初解](initial_schedules.csv)"]
    return "\n".join(text)+"\n"


def run(out):
    if not out.is_relative_to(JMS/"results") or out.is_relative_to(PREVIOUS):
        raise ValueError("Choose the registered 300-second run directory")
    protocol = checked_protocol(out,300)
    old = baseline()
    rows, pairs, inputs = [], [], []
    began=time.monotonic()
    for case in CASES:
        session=None
        try:
            for seed in SEEDS:
                spec=prepared_spec(case,seed,out)
                if session is None:
                    session=audit.NativeSession(spec["config"])
                ref_file=out/"targets"/f"{case}__s{seed}.json"
                ref=audit.read(ref_file)
                inputs.append(dict(case=case,seed=seed,initial_f_A=spec["start_score"]["cmax"],
                                   initial_f_B=spec["start_score"]["secondary"],preparation_s=spec["preparation_seconds"],
                                   schedule_sha256=spec["input_sha256"],schedule=spec["start_schedule"]))
                for method in METHODS:
                    row=endpoint(out,case,seed,method,spec,ref_file,ref,protocol,session)
                    pairs.append(paired(row,old[case,seed,method]))
                    rows.append(row)
                    elapsed=time.monotonic()-began
                    store(out/"validation_status.json",dict(verified=len(rows),expected=75,elapsed_s=elapsed,
                                                           remaining_s=elapsed*(75-len(rows))/len(rows)))
                    print(f"Verified {len(rows)}/75 | {case}, seed {seed}, {method}",flush=True)
        finally:
            if session is not None:
                session.close()
    groups=group(pairs)
    files={"by_seed.csv":rows,"paired_120_vs_300.csv":pairs,"summary.csv":groups,"initial_schedules.csv":inputs}
    for name,records in files.items():
        audit.write_csv(out/name,records)
    note=out/"实验结果.md"
    note.with_suffix(".tmp").write_text(markdown(groups,pairs),encoding="utf-8")
    note.with_suffix(".tmp").replace(note)
    store(out/"validation.json",dict(verified=len(rows),expected=75,complete=True,unique_inputs=len(inputs),
        methods=list(METHODS),matched_budgets=True,full_original_model_and_raw_event_checks=True,
        patience_checked_per_endpoint_s=300,matched_previous_window_s=120,paired_endpoints=len(pairs),
        same_spbs_schedule_hash_and_charge=True,previous_by_seed_sha256=digest(PREVIOUS/"by_seed.csv"),
        protocol_sha256=digest(out/"protocol.json"),files={k:digest(out/k) for k in [*files,note.name]}))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",default=OUTPUT,type=Path)
    run(parser.parse_args().output.resolve())
