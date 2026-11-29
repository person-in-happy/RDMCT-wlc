"""Audit the archive-initialized runs and export Table 4 separately."""
import json
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results" / HERE.name
DATA = OUT / "publication"
sys.path.insert(0, str(HERE.parent / "target_matched_20261127"))
import table4_pooled as layout


def render_tables():
    """Compile the two separate tables without writing to either manuscript."""
    with tempfile.TemporaryDirectory() as scratch:
        subprocess.run(["xelatex", "-halt-on-error", "-interaction=nonstopmode",
                        f"-output-directory={scratch}", "tables.tex"],
                       cwd=DATA, check=True, stdout=subprocess.DEVNULL)
        log = (Path(scratch)/"tables.log").read_text(encoding="utf-8", errors="replace")
        if "Overfull " in log or not re.search(r"\(\s*2\s+pages\)\.", log):
            raise ValueError("Check standalone table pagination and overflow")
        staged = DATA/"tables.tmp.pdf"
        shutil.copyfile(Path(scratch)/"tables.pdf", staged)
        staged.replace(DATA/"tables.pdf")


def publish():
    from publish_matched import CASES, SEEDS, NativeSession, cell, check_point, csv_text, read, sha, write
    from native_audit import verify_cell
    from archive_reference import read_reference

    rows, groups = [], {}
    manifest = read(OUT / "campaign_manifest.json")
    for case in CASES:
        archive = manifest["archive_inputs"][case]
        basic = manifest["baseline_inputs"][case]
        if archive == basic:
            raise ValueError(f"Reference and controls share an input at {case}")
        session = None
        try:
            for seed in SEEDS:
                target = OUT / "targets" / f"{case}__s{seed}.json"
                if not target.exists():
                    continue
                ref = read_reference(case, seed, output=OUT)
                if ref is None or read(target) != ref:
                    raise ValueError(f"Target differs from the verified reference at {target}")
                specfile = OUT / "references" / f"{case}__s{seed}" / case / "spec.json"
                spec = read(specfile)
                if ((ref["case"],ref["seed"],ref["status"]) != (case,seed,"ready")
                        or ref["input_sha256"] != archive
                        or spec["input_sha256"] != ref["input_sha256"]
                        or sha(JMS/spec["start_schedule"]) != ref["input_sha256"]
                        or sha(Path(ref["endpoint"])) != ref["endpoint_sha256"]
                        or sha(Path(ref["schedule_path"])) != ref["schedule_sha256"]):
                    raise ValueError(f"Reference identity or artifact changed for {target}")
                if session is None:
                    session = NativeSession(spec["config"])
                common = dict(case=case, seed=seed, fA_R=ref["fA_R"], T_R=ref["T_R"],
                              reference_sha256=ref["endpoint_sha256"],
                              reference_input_sha256=ref["input_sha256"])
                metrics = read(Path(ref["endpoint"]))["record"]["metrics"]
                full = verify_cell(OUT,case,"full",seed,Path(ref["schedule_path"]),
                                   metrics,spec=spec,session=session)
                replayed = check_point(read(Path(ref["schedule_path"])), metrics, spec)
                if (abs(replayed["cmax"]-ref["fA_R"]) > 1e-7
                        or abs(replayed["secondary"]-ref["f_B"]) > 1e-7):
                    raise ValueError(f"Reference scores differ from the final schedule at {target}")
                rows.append(dict(common, method="full", f_A=ref["f_A"], f_B=ref["f_B"],
                                 stop_seconds=ref["T_R"], reason="reference",
                                 input_sha256=ref["input_sha256"], endpoint_sha256=ref["endpoint_sha256"],
                                 native_rows=full["checked_original_rows"]))
                for method in layout.METHODS[:-1]:
                    folder = OUT/"cells"/f"{case}__{method}__s{seed}"
                    if not (folder/"result.json").is_file():
                        continue
                    control = read(folder/"spec.json")
                    if (control["config"] != spec["config"] or control["reference"] != ref
                            or (control["method"],control["seed"]) != (method,seed)
                            or control["budget_seconds"] != ref["T_R"]
                            or control["input_sha256"] != basic
                            or control["input_sha256"] != sha(JMS/control["start_schedule"])):
                        raise ValueError(f"Control registration differs at {folder}")
                    point = cell(OUT,ref,method,control,session,
                                 control_input_sha256=control["input_sha256"])
                    rows.append(dict(common, method=method, f_A=point["f_A"], f_B=point["f_B"],
                                     stop_seconds=point["evaluation_seconds"], reason=point["stop_reason"],
                                     input_sha256=point["input_sha256"], endpoint_sha256=point["endpoint_sha256"],
                                     native_rows=point["native_rows"]))
        finally:
            if session is not None:
                session.close()
        for method in layout.METHODS:
            group = [row for row in rows if row["case"] == case and row["method"] == method]
            groups[case,method] = dict(case=case,method=method,observations=len(group),
                **{key: statistics.fmean(p[key] for p in group) if group else None for key,_ in layout.METRICS})
    refs = sum(p["method"] == "full" for p in rows)
    done = len(rows) - refs
    complete = (refs, done) == (15, 60)
    table = layout.make_table(CASES,groups)
    if complete:
        table = table.replace("破折号表示缺少对应观测。","")
    table = table.replace(r"\end{minipage}", r"\par $H$ 为污染度阈值。RL-DMCT 使用各算例已核验的历史排程作为初始解。"
        r"四种对照使用同一算例的基础排程。每次对照以配对 RL-DMCT 的实耗为时限。"
        r"若提前达到其工期则立即记录，否则记录时限处的可行排程。$t$ 不包含历史排程的原始生成时间或共享的离线输入核验时间。\end{minipage}")
    write(DATA/"table4.tex", table)
    columns = ["case","seed","method","fA_R","T_R","f_A","f_B","stop_seconds","reason",
               "input_sha256","reference_input_sha256","reference_sha256","endpoint_sha256","native_rows"]
    write(DATA/"by_seed.csv",csv_text(rows,columns))
    write(DATA/"summary.csv",csv_text(groups.values(),["case","method","f_A","f_B","stop_seconds"]))
    report = dict(references=refs,completed=done,complete=complete,
                  table_sha256=sha(DATA/"table4.tex"),
                  endpoints_sha256=sha(DATA/"by_seed.csv"),summary_sha256=sha(DATA/"summary.csv"))
    if complete:
        render_tables()
        report["pdf_sha256"] = sha(DATA/"tables.pdf")
    write(DATA/"publication.json",json.dumps(report,indent=2)+"\n")
    return report


if __name__ == "__main__":
    print(publish(),flush=True)
