"""Monitor the registered experiment, then update the two papers from verified results."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import psutil

import run
import update_table


HERE = Path(__file__).resolve().parent
PAPER = HERE.parents[1]
CAMPAIGN = PAPER / "results" / HERE.name
SOLVER = PAPER / ".solver_env/Scripts/python.exe"
REVISION = PAPER / "revisions/20261203_table3b_matched"
SOURCES = tuple(Path(s) for s in update_table.FILES)
sys.path.insert(0, str(PAPER / "tools"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def copy(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def run_tool(python, script, *args):
    subprocess.run([str(python), "-B", "-u", "-X", "utf8", str(HERE / script), *map(str, args)], check=True)


def stage_paper(stage):
    inputs = dict.fromkeys(SOURCES)
    for rel in ("latexmkrc", "cas-dc.cls", "cas-common.sty", "thumbnails/cas-email.jpeg",
                "submission/manuscript_frame_en.tex", "submission/submission_metadata.json",
                "submission/JMS_CAS_highlights.txt"):
        inputs[Path(rel)] = None
    for rel in (SOURCES[0], SOURCES[2]):
        tex = (PAPER / rel).read_text("utf-8")
        dirs = [Path(".")]
        for group in re.findall(r"\\graphicspath\{((?:\{[^{}]*\})+)\}", tex):
            dirs.extend(Path(item) for item in re.findall(r"\{([^{}]*)\}", group))
        for name in re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]+)\}", tex):
            asset = Path(name)
            suffixes = (asset.suffix,) if asset.suffix else (".pdf", ".png", ".jpg", ".jpeg")
            match = next((d / asset.with_suffix(ext) for d in dirs for ext in suffixes
                          if (PAPER / d / asset.with_suffix(ext)).is_file()), None)
            if match is None or not (PAPER / match).resolve().is_relative_to(PAPER):
                raise ValueError(f"Unresolved local figure {name} in {rel}")
            inputs[match] = None
    for rel in inputs:
        copy(PAPER / rel, stage / rel)
    return {rel: (stage / rel).read_bytes() for rel in inputs}


def check_panel(stage, originals):
    from assemble_submission_en import environments
    from build_submission_en import numeric_panels
    label = "tab:mixed-ablation-cn"
    tables = []
    for rel in (SOURCES[0], SOURCES[2]):
        before = originals[rel].decode("utf-8")
        after = (stage / rel).read_text("utf-8")
        for name in ("abstract", "section"):
            if name == "abstract":
                pattern = r"\\begin\{abstract\}.*?\\end\{abstract\}"
            else:
                pattern = r"\\section\{(?:引言|Introduction)\}.*?(?=\\section\{)"
            old = re.search(pattern, before.replace("\r\n", "\n"), re.S)
            new = re.search(pattern, after, re.S)
            if not old or not new or old[0] != new[0]:
                raise ValueError(f"{rel} protected {name} changed")
        old_panels, new_panels = (numeric_panels(environments(x, "table")[label]) for x in (before, after))
        if len(new_panels) != 3 or any(old_panels[i] != new_panels[i] for i in (0, 2)):
            raise ValueError(f"Unexpected change in {rel} panel (a) or (c)")
        tables.append(new_panels)
    if tables[0] != tables[1]:
        raise ValueError("Table 3 numeric rows differ between the Chinese and English papers")
    frame = (stage / "submission/manuscript_frame_en.tex").read_text("utf-8")
    body = (stage / SOURCES[1]).read_text("utf-8")
    if frame.replace(r"\input{submission/manuscript_body_en}", body.strip()) != (stage / SOURCES[2]).read_text("utf-8"):
        raise ValueError("The English source differs from its editable body and submission frame")


def build(stage, work, before):
    import pymupdf
    import build_submission_en as en
    import build_submission_final_cn as cn

    check_panel(stage, before)
    cn.PAPER = stage
    cn.publish()
    cn_qa = stage / "revisions/20261203_qualitative_abstract"
    cn_report = json.loads((cn_qa / "build_report.json").read_bytes())
    en.PAPER, en.ART = stage, stage / "figures/submission_en_current"
    en.OUT = stage / "output/submission"
    for name in (*en.DOCUMENTS, "Submission_Metadata.txt"):
        copy(PAPER / "output/submission" / name, en.OUT / name)
    pdf, warnings = en.compile_tex(stage / SOURCES[2], work / "build_en")
    english_package = en.package(pdf)
    for rel in ("JMS_Submission_EN.pdf", "output/pdf/JMS_Submission_EN.pdf"):
        copy(pdf, stage / rel)
    previews = work / "proof"
    previews.mkdir()
    cn_page = cn_report["manuscript"]["labels"]["tab:mixed-ablation-cn"]["page"]
    en_aux = (work / "build_en/JMS_Submission_EN_cas_dc.aux").read_text("utf-8")
    en_page = int(re.search(r"\\newlabel\{tab:mixed-ablation-cn\}\{\{3\}\{(\d+)\}", en_aux)[1])
    for language, path, page in (("cn", stage / "JMS_Review_CN.pdf", cn_page), ("en", pdf, en_page)):
        with pymupdf.open(path) as document:
            text = document[page-1].get_text()
            if any(key not in text for key in ("B6", "D6", "E6", "HEM")):
                raise ValueError(f"{language} Table 3 is incomplete on the expected page {page}")
        prefix = previews / f"table3_{language}"
        rendered = subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page), "-r", "150", "-png", "-singlefile",
                                   str(path), str(prefix)], capture_output=True)
        if rendered.returncode or b"Syntax Error" in rendered.stderr:
            # Some MiKTeX Poppler builds omit Adobe-GB1 mappings and return success on missing glyphs.
            with pymupdf.open(path) as document:
                document[page-1].get_pixmap(dpi=150, alpha=False).save(prefix.with_suffix(".png"))
    return dict(cn_pages=cn_report["manuscript"]["pages"], cn_table_page=cn_page, en_table_page=en_page,
                independently_rebuilt_cn=cn_report["external_rebuild_matches"], english_package=english_package,
                english_latex_warnings=warnings), previews


def deliver():
    run_tool(SOLVER, "publication.py", "--publish")
    certificate = CAMPAIGN / "publication/validation.json"
    with tempfile.TemporaryDirectory(prefix="jms_table3b_") as temp:
        work = Path(temp)
        stage = work / "manuscripts/JMS-version"
        before = stage_paper(stage)
        for name in ("update_table.py", "update_citations.py"):
            run_tool(SOLVER, name, "--campaign", CAMPAIGN, "--paper", stage, "--apply")
        report, previews = build(stage, work, before)
        outputs = [*SOURCES, Path("JMS_Review_CN.pdf"), Path("JMS_Submission_EN.pdf"),
                   Path("output/pdf/JMS_Submission_EN.pdf"), Path("output/JMS_CN_submission_final.zip")]
        for name in ("JMS_Submission_EN.pdf", "JMS_Submission_EN.zip", "JMS_LaTeX_Source.zip"):
            outputs.append(Path("output/submission") / name)
        if (PAPER / "output/pdf/JMS_Review_CN.pdf").exists():
            copy(stage / "JMS_Review_CN.pdf", stage / "output/pdf/JMS_Review_CN.pdf")
            outputs.append(Path("output/pdf/JMS_Review_CN.pdf"))
        for rel, data in before.items():
            if (PAPER / rel).read_bytes() != data:
                raise RuntimeError(f"{rel} changed during the isolated build; repeat against the current paper.")
        originals = {PAPER / rel: (PAPER / rel).read_bytes() for rel in outputs}
        updated = {PAPER / rel: (stage / rel).read_bytes() for rel in outputs}
        for rel in SOURCES:
            baseline = REVISION / "before" / rel
            if not baseline.exists():
                baseline.parent.mkdir(parents=True, exist_ok=True)
                baseline.write_bytes(before[rel])
        update_table.install({p: d for p, d in updated.items() if d != originals[p]}, originals)
        for item in previews.iterdir():
            copy(item, REVISION / item.name)
        report.update(publication_certificate_sha256=sha(certificate.read_bytes()),
                      output_sha256={p.relative_to(PAPER).as_posix(): sha(d) for p,d in updated.items()},
                      scope="Table 3(b), its notes and direct references in the bilingual text. Panels (a) and (c) preserved.")
        run.write(REVISION / "delivery.json", report)
        return report


def controller_alive():
    target = os.path.normcase(str(HERE / "run.py"))
    for process in psutil.process_iter(["cmdline"]):
        try:
            args = process.info["cmdline"] or []
            if any(os.path.normcase(arg) == target for arg in args) and args[-3:] == ["--cases", "D6", "E6"]:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def checked_delivery():
    path = REVISION / "delivery.json"
    if not path.exists():
        return False
    proof = json.loads(path.read_bytes())
    if sha((CAMPAIGN / "publication/validation.json").read_bytes()) != proof["publication_certificate_sha256"]:
        raise ValueError("Published table certificate has changed")
    for name, expected in proof["output_sha256"].items():
        if sha((PAPER / name).read_bytes()) != expected:
            raise ValueError(f"Previously delivered file has since changed: {name}")
    return True


def monitor(watch):
    if checked_delivery():
        print("The verified table has already been delivered.", flush=True)
        return 0
    last_display = None
    child = None
    last_attempt = None
    b6_certificate = CAMPAIGN / "B6_from_3c/validation.json"
    if watch and not b6_certificate.exists():
        run_tool(SOLVER, "historical_secondary.py")
        run_tool(SOLVER, "historical_b6.py", "--materialize")
    while True:
        raw = CAMPAIGN / "status.json"
        status = run.read(raw) if raw.exists() else {}
        de_done = sum((CAMPAIGN/"cells"/run.cell_id(c,s,m)/"result.json").is_file()
                      for c in ("D6","E6") for s in (1,2,3) for m in run.METHODS)
        b6_done = 0
        if b6_certificate.exists():
            evidence = run.read(b6_certificate)
            if (evidence["state"], evidence["validated"], evidence["physical_replays"]) != ("complete", 15, 15):
                raise ValueError("Incomplete B6 archive certificate")
            b6_done = 15
        if de_done + b6_done == 45:
            report = deliver()
            run.write(CAMPAIGN/"delivery_status.json",
                      dict(state="complete", completed=45, total=45, updated_epoch_s=time.time(),
                           evidence=str(REVISION/"delivery.json"), publication_certificate_sha256=report["publication_certificate_sha256"]))
            print(f"Verified bilingual delivery: {REVISION / 'delivery.json'}", flush=True)
            return 0
        state = status.get("state", "waiting")
        end_state = state == "failed" and status.get("total") == 30
        remaining = status.get("estimated_remaining_wall_s")
        elapsed = time.time()-status["first_start_epoch_s"] if status.get("first_start_epoch_s") else None
        summary = dict(state="experiment_failed" if end_state else "running", de_receipts=de_done, de_total=30,
                       b6_validated=b6_done, completed=de_done+b6_done, total=45,
                       elapsed_wall_s=elapsed, estimated_remaining_wall_s=remaining,
                       estimated_total_wall_s=elapsed+remaining if elapsed is not None and remaining is not None else None,
                       estimated_basis=status.get("estimated_basis"), updated_epoch_s=time.time(),
                       failed_cells=status.get("failed_cells", {}), active=list(status.get("active", {})),
                       b6_reference="Table 3(c) original B6 references and their matched first-stop controls.")
        run.write(CAMPAIGN / "delivery_status.json", summary)
        display = (de_done, state, tuple(summary["active"]))
        if last_display != display:
            print(f"Table 3(b) {b6_done + de_done}/45 | D6/E6 {de_done}/30 | failed {len(summary['failed_cells'])}"
                  f" | {state} | elapsed {run.clock_text(elapsed)} | total ~{run.clock_text(summary['estimated_total_wall_s'])}"
                  f" | remaining ~{run.clock_text(remaining)}"
                  f" | {', '.join(summary['active'])}", flush=True)
            last_display = display
        if end_state or not watch:
            return 1 if end_state else 2
        if not controller_alive():
            if child is not None and child.poll() is None:
                time.sleep(5)
                continue
            if last_attempt is not None and time.time() - last_attempt < 180:
                raise RuntimeError("D6/E6 controller exited repeatedly. See status.json and the worker log.")
            child = subprocess.Popen([str(SOLVER), "-B", "-u", "-X", "utf8", str(HERE/"run.py"), "--cases","D6","E6"])
            last_attempt = time.time()
        time.sleep(30)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-setup", action="store_true", help="Verify the source, assets, panel and PDF tools, without editing.")
    parser.add_argument("--once", action="store_true", help="Check once. Do not launch a solver controller.")
    args = parser.parse_args()
    if args.check_setup:
        import pymupdf
        with tempfile.TemporaryDirectory(prefix="jms_table3b_setup_") as temp:
            stage = Path(temp)/"JMS-version"
            inputs = stage_paper(stage)
            check_panel(stage, inputs)
        for tool in ("pdflatex", "xelatex", "latexmk", "pdftoppm"):
            if not shutil.which(tool):
                raise FileNotFoundError(tool)
        print("Checked sources, figures, unchanged panels, bilingual assembly and PDF toolchain.")
    else:
        with run.controller_lock(CAMPAIGN/"delivery.lock"):
            try:
                sys.exit(monitor(not args.once))
            except Exception as exc:
                run.write(CAMPAIGN/"delivery_status.json", dict(state="needs_attention", error=str(exc), updated_epoch_s=time.time()))
                raise
