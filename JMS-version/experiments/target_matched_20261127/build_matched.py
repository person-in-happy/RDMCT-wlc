"""Build and inspect the target-matched manuscript and its historical supplement."""

import argparse
import csv
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from uuid import uuid4

JMS = Path(__file__).resolve().parents[2]
REV = JMS / "revisions/20261127_target_matched"
OUT = JMS / "results/target_matched_20261127"
SOURCE = JMS / "JMS_Review_CN.tex"
SUPPLEMENT = REV / "historical_tables_CN.tex"
LABELS = {4: "tab:matched-objectives-cn", 5: "tab:mixed-ablation-cn"}


class LayoutChanged(RuntimeError):
    """A registered input or the destination PDF changed during this build."""


def sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def compact(s):
    return re.sub(r"[\s\-–—−]+", "", unicodedata.normalize("NFKC", s)).casefold()


def render(source, work, required):
    job = source.stem + "_" + uuid4().hex[:16]
    cmd = [
        "xelatex",
        "-interaction=nonstopmode",
        "-halt-on-error",
        "-file-line-error",
        "-recorder",
        "-jobname=" + job,
        "-output-directory=" + str(work),
        source.name,
    ]
    inputs = None
    for count in range(1, 5):
        proc = subprocess.run(cmd, cwd=source.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if proc.returncode:
            raise RuntimeError(proc.stdout[-4300:].decode("utf8", errors="replace"))
        log = (work / (job + ".log")).read_text(encoding="utf8", errors="replace")
        fls = (work / (job + ".fls")).read_text(encoding="utf8", errors="replace").splitlines()
        found = set()
        for line in fls:
            if line.startswith("INPUT "):
                p = (source.parent / line[6:]).resolve()
                if (
                    p.is_file()
                    and p.is_relative_to(JMS)
                    and not p.is_relative_to(work)
                    and p.suffix.lower() in {".tex", ".cls", ".sty", ".pdf", ".png", ".jpg", ".bib", ".def"}
                ):
                    found.add(p)
        if not required.issubset(found):
            raise ValueError(f"TeX did not use the registered source inputs: {required-found}")
        hashes = {str(p.relative_to(JMS)): sha(p) for p in sorted(found)}
        if inputs is not None and inputs != hashes:
            raise LayoutChanged("Sources changed during layout; retry with the latest table snapshot")
        inputs = hashes
        if count > 1 and not re.search(
            r"Rerun to get (?:cross-references|outlines) right|" r"Label\(s\) may have changed", log, re.I
        ):
            break
    bad = [
        s.strip()
        for s in log.splitlines()
        if re.search(
            r"undefined (?:references|citations|on input)|multiply defined|Float too large|Missing character:|"
            r"Rerun to get (?:cross-references|outlines) right|Label\(s\) may have changed|^Overfull ",
            s,
            re.I,
        )
    ]
    if bad:
        raise ValueError("\n".join(bad[:16]))
    return work / (job + ".pdf"), (work / (job + ".aux")).read_text(encoding="utf8"), inputs


def table_pages(aux):
    pages = {}
    for n, label in LABELS.items():
        found = re.findall(r"\\newlabel\{" + re.escape(label) + r"\}\{\{(\d+)\}\{(\d+)\}", aux)
        if len(found) != 1 or int(found[0][0]) != n:
            raise ValueError(f"Table {n} numbering or page unresolved: {found}")
        pages[n] = int(found[0][1])
    return pages


def inspect(file, numbers, work, out):
    import pymupdf as fitz

    coverage = json.loads((out / "publication.json").read_bytes())
    with (out / "summary.csv").open(encoding="utf-8-sig", newline="") as f:
        groups = list(csv.DictReader(f))
    names = {
        "fa_only": "仅优化",
        "fb_only": "仅优化",
        "nsga2": "NSGAII",
        "lex_scip": "顺序SCIP",
        "no_rerank": "关闭重排",
        "no_spbs": "移除SPBS",
        "hem": "HEM选割",
        "scip_default": "SCIP默认选割",
    }
    with fitz.open(file) as doc:
        for n, page_no in numbers.items():
            page = doc[page_no - 1]
            body = compact(page.get_text())
            pairs = coverage[f"table{n}_pairs"]
            denom = 60 if n == 4 else 12
            printed = [
                f"表{n}",
                "参考工期",
                "首次命中",
                "截止时点",
                "右删失",
                f"已核验{pairs}/{denom}个对照",
                "种子1", "种子2", "种子3",
            ]
            if n == 5:
                printed += ["常规卸片", "4，10"]
            for token in printed:
                if compact(token) not in body:
                    raise ValueError(f"Printed table {n} or its footnote is incomplete: {token}")
            for r in groups:
                if (
                    int(r["completed"])
                    and ((r["method"] in ("fa_only", "fb_only", "nsga2", "lex_scip")) == (n == 4))
                    and compact(names[r["method"]]) not in body
                ):
                    raise ValueError(f"Missing printed row {r['method']} on table {n} page")
            for x0, y0, x1, y1, *_ in page.get_text("words"):
                if x0 < -1 or y0 < -1 or x1 > page.rect.width + 1 or y1 > page.rect.height + 1:
                    raise ValueError(f"Printed content extends outside table {n} page")
            page.get_pixmap(matrix=fitz.Matrix(1.45, 1.45), alpha=False).save(work / f"table{n}_page.png")
        return len(doc)


def pdf_check(candidate, pages, work, out):
    if importlib.util.find_spec("pymupdf"):
        return inspect(candidate, pages, work, out)
    for path in [shutil.which("python"), "G:/conda/python.exe"]:
        if not path or not Path(path).is_file() or Path(path).resolve() == Path(sys.executable).resolve():
            continue
        if subprocess.run([path, "-c", "import pymupdf"], capture_output=True).returncode == 0:
            return int(
                subprocess.check_output(
                    [
                        path,
                        "-B",
                        "-X",
                        "utf8",
                        str(Path(__file__).resolve()),
                        "--inspect",
                        str(candidate),
                        str(pages[4]),
                        str(pages[5]),
                        str(work),
                        "--output",
                        str(out),
                    ]
                )
            )
    raise RuntimeError("PyMuPDF is needed to inspect the final numbered table pages")


def build(output=OUT, *, preview=False, require_complete=False):
    out = Path(output).resolve()
    pubfile = out / "publication.json"
    manifest = json.loads(pubfile.read_bytes())
    if require_complete and not manifest["complete"]:
        raise ValueError("Final publication requires 15 table 4 and 3 table 5 references, and 72 matched comparisons")
    digest = sha(pubfile)
    required = {REV / name for name, h in manifest["table_inputs"].items() if sha(REV / name) == h}
    if len(required) != 4:
        raise ValueError("Manuscript table files do not match the audited publication")
    target = REV / "preview" if preview else REV
    target.mkdir(exist_ok=True)
    pdf = (target if preview else JMS) / (SOURCE.stem + ".pdf")
    prior = sha(pdf) if pdf.exists() else None
    (JMS / "output").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="target_paper_", dir=JMS / "output") as tmp:
        work = Path(tmp).resolve()
        article, aux, inputs = render(SOURCE, work, required | {SOURCE})
        supp, _, extra = render(SUPPLEMENT, work, {SUPPLEMENT})
        inputs.update(extra)
        pages = table_pages(aux)
        page_count = pdf_check(article, pages, work, out)
        if (
            sha(pubfile) != digest
            or any(sha(JMS / p) != h for p, h in inputs.items())
            or (sha(pdf) if pdf.exists() else None) != prior
        ):
            raise LayoutChanged("Publication changed during layout; retry from the new inputs")
        report = dict(
            preview=preview,
            complete=manifest["complete"],
            references=manifest["references"],
            table4_references=manifest["table4_references"],
            table5_references=manifest["table5_references"],
            table4_pairs=manifest["table4_pairs"],
            table5_pairs=manifest["table5_pairs"],
            pages=page_count,
            table4_page=pages[4],
            table5_page=pages[5],
            raw_publication_sha256=digest,
            pdf_sha256=sha(article),
            supplement_sha256=sha(supp),
            source_inputs=inputs,
        )
        for n in (4, 5):
            (work / f"table{n}_page.png").replace(target / f"table{n}_page.png")
        supp.replace(target / (SUPPLEMENT.stem + ".pdf"))
        article.replace(pdf)
        stamp = target / (".build_report_" + uuid4().hex + ".tmp")
        stamp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        stamp.replace(target / "build_report.json")
    return report


def build_with_retry(output, *, preview=False, require_complete=False):
    for attempt in range(3):
        try:
            return build(output, preview=preview, require_complete=require_complete)
        except LayoutChanged as exc:
            if attempt == 2:
                raise
            print(f"{exc}. Retrying in {attempt + 1}s.", file=sys.stderr, flush=True)
            time.sleep(attempt + 1)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, default=OUT)
    p.add_argument("--preview", action="store_true")
    p.add_argument("--require-complete", action="store_true")
    p.add_argument("--inspect", nargs=4)
    args = p.parse_args()
    if args.inspect:
        pdf, page4, page5, work = args.inspect
        print(inspect(Path(pdf), {4: int(page4), 5: int(page5)}, Path(work), args.output))
    else:
        r = build_with_retry(args.output, preview=args.preview, require_complete=args.require_complete)
        print(json.dumps({k: v for k, v in r.items() if k != "source_inputs"}, ensure_ascii=False))
