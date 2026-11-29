"""Publish one stopping endpoint per completed Table 4 method, case and seed."""
import argparse
import csv
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results/target_matched_20261127"
DATA = OUT / "table4_pooled"
REV = JMS / "revisions/20261128_table4_pooled"
SOURCE = JMS / "JMS_Review_CN.tex"
WARM = JMS / "results/table4_warm16_20261128"
WARM_CODE = HERE.parent / "table4_warm16_20261128"
METHODS = ("fa_only", "fb_only", "nsga2", "lex_scip", "full")
METRICS = (("f_A", "$f_A$"), ("f_B", "$f_B$"), ("stop_seconds", "$t$"))


def make_table(cases, groups):
    endrow = r"\\"
    lines = [r"\setlength{\tabcolsep}{4pt}",
             r"\begin{tabular*}{\textwidth}{@{\extracolsep{\fill}}cccccccc@{}}\toprule",
             r"片数 & $H$ & 指标 & 仅优化$f_A$ & 仅优化$f_B$ & NSGA-II & 顺序SCIP & RL-DMCT" + endrow]
    for case in cases:
        lines.append(r"\midrule")
        n, h = case[1:].split("_h")
        for index, (key, label) in enumerate(METRICS):
            fields = [r"\multirow{3}{*}{"+n+"}" if not index else "",
                      r"\multirow{3}{*}{"+h+"}" if not index else "", label]
            for method in METHODS:
                value = groups[case, method][key]
                digits = 3 if key == "stop_seconds" and value is not None and value < 1 else 2
                fields.append("—" if value is None else f"{value:.{digits}f}".rstrip("0").rstrip("."))
            lines.append(" & ".join(fields) + endrow)
    lines.extend([r"\bottomrule\end{tabular*}\par\smallskip", r"\begin{minipage}{\textwidth}\footnotesize",
        r"对照列给出各次停机排程的平均工期$f_A$（s）、平均工艺得分$f_B$（等效秒）和平均停机用时$t$（s）。"
        r"RL-DMCT列给出完整算法最终交付时三项指标的均值。破折号表示缺少对应观测。",
        r"\end{minipage}"])
    return "\n".join(lines)+"\n"


def publish():
    from publish_matched import (CASES, SEEDS, NativeSession, cell,
        csv_text, long_inputs, read_reference, sha, write)
    endpoints, groups = [], {}
    for case in CASES:
        warm = case.startswith("n16_")
        root = WARM if warm else OUT
        session = None
        try:
            for seed in SEEDS:
                if warm:
                    if not (root / "targets" / f"{case}__s{seed}.json").exists():
                        continue
                    if str(WARM_CODE) not in sys.path:
                        sys.path.insert(0, str(WARM_CODE))
                    from warm_inputs import warm_spec
                    from warm_reference import read_reference as read_warm_reference
                    ref = read_warm_reference(case, seed, output=root)
                else:
                    ref = read_reference(case, seed, output=root)
                if ref is None:
                    continue
                if session is None:
                    spec = warm_spec(case, output=root) if warm else long_inputs.case_spec(case)
                    session = NativeSession(spec["config"])
                base = dict(case=case, seed=seed, fA_R=ref["fA_R"], T_R=ref["T_R"],
                            protocol="warm16_stagnation" if warm else "registered_small",
                            input_sha256=spec["input_sha256"],
                            reference_sha256=ref["endpoint_sha256"])
                endpoints.append(dict(base, method="full", f_A=ref["f_A"], f_B=ref["f_B"],
                    stop_seconds=ref["T_R"], reason="reference", endpoint_sha256=ref["endpoint_sha256"]))
                for method in METHODS[:-1]:
                    verified = cell(root, ref, method, spec, session)
                    if verified is None:
                        continue
                    t = verified["hit_time_seconds"] if verified["target_hit"] else ref["T_R"]
                    assert abs(t-verified["evaluation_seconds"]) < .025
                    endpoints.append(dict(base, method=method, f_A=verified["f_A"], f_B=verified["f_B"],
                        stop_seconds=t, reason=verified["stop_reason"], endpoint_sha256=verified["endpoint_sha256"]))
        finally:
            if session is not None:
                session.close()
        for method in METHODS:
            subset = [r for r in endpoints if r["case"]==case and r["method"]==method]
            groups[case,method] = dict(case=case, method=method, observations=len(subset),
                **{key: statistics.fmean(r[key] for r in subset) if subset else None for key,_ in METRICS})
    refs = sum(r["method"]=="full" for r in endpoints)
    done = len(endpoints)-refs
    table = REV/"table4.tex"
    coverage = REV/"coverage.tex"
    write(table, make_table(CASES, groups))
    notes = f"表~\\ref{{tab:matched-objectives-cn}}汇总了{refs}次完整算法运行和{done}次对照运行的终点。"
    warm_controls = [r for r in endpoints if r["protocol"] == "warm16_stagnation" and r["method"] != "full"]
    if len(warm_controls) == 24 and all(r["reason"] == "initial_hit" for r in warm_controls):
        notes += "两组16片算例中，四种对照的共同初解均已达到对应的参考工期，表中对照用时为准备该初解的时间。"
    write(coverage, notes + "\n")
    write(DATA/"by_seed.csv", csv_text(endpoints, ["case","seed","method","fA_R","T_R","f_A","f_B",
                                            "stop_seconds","reason","protocol","input_sha256","reference_sha256","endpoint_sha256"]))
    write(DATA/"summary.csv", csv_text(groups.values(), ["case","method","observations","f_A","f_B","stop_seconds"]))
    report = dict(references=refs, completed=done, complete=(refs,done)==(15,60),
                  table_sha256=sha(table),coverage_sha256=sha(coverage),summary_sha256=sha(DATA/"summary.csv"),
                  endpoints_sha256=sha(DATA/"by_seed.csv"))
    write(DATA/"publication.json",json.dumps(report,indent=2)+"\n")
    return report


def build():
    import pymupdf
    from build_matched import render, sha, table_pages
    dest = SOURCE.with_suffix(".pdf")
    reportfile = DATA/"publication.json"
    report = json.loads(reportfile.read_bytes())
    inputs = {REV/"table4.tex",REV/"coverage.tex",SOURCE}
    if sha(REV/"table4.tex")!=report["table_sha256"] or sha(REV/"coverage.tex")!=report["coverage_sha256"]:
        raise ValueError("Table inputs do not match the audited publication")
    (JMS/"output").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=JMS/"output",prefix="table4_pooled_") as temp:
        work=Path(temp)
        before=sha(dest)
        pdf,aux,used=render(SOURCE,work,inputs)
        pages=table_pages(aux)
        with pymupdf.open(pdf) as doc:
            page=doc[pages[4]-1]
            page_text="".join(page.get_text().split())
            if "顺序SCIP" not in page_text or "平均停机用时" not in page_text:
                raise ValueError("Table 4 or its units are missing on the labelled page")
            if "历史排程列" in page_text:
                raise ValueError("Table 4 still includes the archived-schedule column")
            ablation_page = "".join(doc[pages[5]-1].get_text().split())
            if "选割轮数" not in ablation_page or "到时未命中" in ablation_page:
                raise ValueError("Table 5 must display only the original component ablation")
            if any(x0 < -1 or y0 < -1 or x1>page.rect.width+1 or y1>page.rect.height+1
                   for x0,y0,x1,y1,*_ in page.get_text("words")):
                raise ValueError("Table page exceeds the printed area")
            page.get_pixmap(matrix=pymupdf.Matrix(1.45,1.45),alpha=False).save(work/"table4.png")
            page_count=len(doc)
        if before!=sha(dest) or any(sha(JMS/name)!=digest for name,digest in used.items()):
            raise RuntimeError("Manuscript changed during compilation; retry after saving edits")
        digest=sha(pdf)
        try:
            os.replace(pdf,dest)
        except PermissionError:
            # Some Windows PDF readers allow writes but deny replacing an open file.
            with dest.open("r+b") as target, pdf.open("rb") as src:
                shutil.copyfileobj(src,target)
                target.truncate()
                target.flush()
                os.fsync(target.fileno())
        if sha(dest)!=digest:
            raise IOError("Published PDF digest differs from the compiled document")
        os.replace(work/"table4.png", REV/"table4_page.png")
        rec=dict(report, pages=page_count, table4_page=pages[4], table5_page=pages[5],
                 pdf_sha256=digest, source_sha256=sha(SOURCE))
        tmp=REV/"build_report.tmp"
        tmp.write_text(json.dumps(rec,indent=2)+"\n",encoding="utf8")
        tmp.replace(REV/"build_report.json")
    return rec


def follow():
    from runner import controller_lock
    previous=None
    with controller_lock(DATA/"publication.lock") as owner:
        if not owner:
            return
        while True:
            status=json.loads((OUT/"status.json").read_bytes())
            warmfile = WARM / "status.json"
            warm = json.loads(warmfile.read_bytes()) if warmfile.exists() else {}
            warm_counts = (len(list((WARM/"targets").glob("*.json"))),
                           sum(1 for _ in (WARM/"cells").glob("*/result.json")), warm.get("mode"))
            signature=(status["refs_ready"],status["completed"],status["mode"],warm_counts)
            if signature!=previous:
                try:
                    report=publish()
                    subprocess.run([pdf_python(),"-B","-X","utf8",__file__,"--build"],check=True)
                    print(f"Published {report['completed']}/60 controls and {report['references']}/15 references.",flush=True)
                    previous=signature
                except Exception as exc:
                    print(f"Publication pending: {exc}",flush=True)
                    time.sleep(45)
                    continue
            if status["mode"] in ("paused","failed","finished") and warm.get("mode") in ("paused","failed","finished"):
                return
            time.sleep(45)


def pdf_python():
    import importlib.util
    if importlib.util.find_spec("pymupdf"):
        return sys.executable
    return "G:/conda/python.exe"


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--follow",action="store_true")
    mode.add_argument("--build",action="store_true")
    args=parser.parse_args()
    if args.build:
        print(build(),flush=True)
    elif args.follow:
        sys.path.insert(0,str(HERE.parent/"lex_campaign_20261127"))
        follow()
    else:
        print(publish(),flush=True)
