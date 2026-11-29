"""Publish the current review PDF after Table 4 has 75 audited endpoints."""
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
import unicodedata
import uuid

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results" / HERE.name
REV = JMS / "revisions/20261127_table4_comparators"
SOURCE = JMS / "JMS_Review_CN.tex"
PDF = SOURCE.with_suffix(".pdf")
PANEL = REV / "table4_fixed_budget.tex"
LABELS = {4: "tab:matched-objectives-cn", 5: "tab:mixed-ablation-cn"}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compact(text):
    return re.sub(r"[\s\-–—−]+", "", unicodedata.normalize("NFKC", text)).casefold()


def labels(aux):
    content = aux.read_text(encoding="utf8", errors="replace")
    pages = {}
    for number, name in LABELS.items():
        matches = re.findall(r"\\newlabel\{" + re.escape(name) + r"\}\{\{(\d+)\}\{(\d+)\}", content)
        if len(matches) != 1 or int(matches[0][0]) != number:
            raise ValueError(f"Expected exactly one label for table {number} ({name}); found {matches}")
        pages[number] = int(matches[0][1])
    return pages


def inspect_pdf(pdf, page4, page5, panel, png):
    import pymupdf
    with pymupdf.open(pdf) as doc:
        table = doc[page4 - 1]
        texts = [compact(doc[i - 1].get_text()) for i in (page4, page5)]
        if (not all(x in texts[0] for x in ("表4", "nsgaii", "顺序scip", "rldmct"))
                or "表5" not in texts[1]):
            raise ValueError("Rendered captions or comparator names missing on the numbered table pages")
        header = [(n, s, r) for n in table.search_for("NSGA") for s in table.search_for("SCIP")
                  for r in table.search_for("RL-DMCT")
                  if n.x1 < s.x0 < r.x0 and max(n.y0, s.y0, r.y0) - min(n.y0, s.y0, r.y0) < 3]
        if not header:
            raise ValueError("The NSGA-II, sequential SCIP and RL-DMCT headers do not line up")
        top = min(n.y0 for n, _, _ in header)
        def cell_text(word):
            return "—" if word in {"—", "–", "−"} else word
        numeric = [w for w in table.get_text("words") if w[1] > top
                   and re.fullmatch(r"\d+(?:\.\d+)?|—", cell_text(w[4]))]
        center = lambda w: (w[1] + w[3]) / 2
        numeric.sort(key=center)
        lines = []
        for word in numeric:
            if not lines or abs(center(lines[-1][0]) - center(word)) > 1.8:
                lines.append([])
            lines[-1].append(word)
        for line in lines:
            line.sort(key=lambda w: w[0])
        rows = []
        for raw in panel.read_text(encoding="utf8").splitlines():
            cells = raw.rstrip().removesuffix(r"\\").split("&")
            if len(cells) == 8 and cells[2].strip() in ("$f_A$", "$f_B$"):
                rows.append([s.strip() for s in cells[3:]])
        if len(rows) != 10:
            raise ValueError("Expected two objective rows for each of the five case configurations")
        used = 0
        for row in rows:
            for i in range(used, len(lines)):
                words = lines[i]
                if [cell_text(w[4]) for w in words][-5:] == row:
                    box = table.rect
                    if any(w[0] < 4 or w[1] < 4 or w[2] > box.width - 4 or w[3] > box.height - 4
                           for w in words[-5:]):
                        raise ValueError("Table 4 data extend outside the printable page")
                    used = i + 1
                    break
            else:
                raise ValueError(f"Could not verify the five values on the same printed row: {row}")
        last_bottom = max(w[3] for w in lines[used - 1][-5:])
        note_text = compact(table.get_text(clip=pymupdf.Rect(0, last_bottom - 1., table.rect.width,
                                                            table.rect.height)))
        if "三个配对种子的均值" not in note_text or "等效秒" not in note_text:
            raise ValueError("The sampling and unit footnote is missing below the last Table 4 row")
        image = table.get_pixmap(matrix=pymupdf.Matrix(1.6, 1.6), alpha=False)
        image.save(png)
        return dict(pages=len(doc), table4_page=page4, table5_page=page5,
                    numeric_cells_verified=sum(cell != "—" for row in rows for cell in row),
                    pending_cells_verified=sum(cell == "—" for row in rows for cell in row),
                    footnote_on_table_page=True, rendered_pixels=[image.width, image.height])


def visual_check(pdf, pages, work):
    png = work / "table4_page.png"
    if importlib.util.find_spec("pymupdf"):
        return inspect_pdf(pdf, pages[4], pages[5], PANEL, png)
    # The project SCIP interpreter and the PDF renderer live in separate
    # environments on the research workstation.
    for program in dict.fromkeys([shutil.which("python"), "G:/conda/python.exe"]):
        if not program or not Path(program).is_file() or Path(program).resolve() == Path(sys.executable).resolve():
            continue
        if subprocess.run([program, "-c", "import pymupdf"], capture_output=True).returncode:
            continue
        command = [program, "-B", "-X", "utf8", str(Path(__file__).resolve()), "--inspect", str(pdf),
                   str(pages[4]), str(pages[5]), str(PANEL), str(png)]
        return json.loads(subprocess.check_output(command))
    raise RuntimeError("PyMuPDF is required for the CJK layout and numeric checks")


def local_inputs(fls, work):
    paths = set()
    for line in fls.read_text(encoding="utf8", errors="replace").splitlines():
        if line.startswith("INPUT "):
            p = (JMS / line[6:]).resolve()
            if (p.is_relative_to(JMS) and not p.is_relative_to(work) and p.is_file()
                    and p.suffix.lower() in {".tex", ".cls", ".sty", ".pdf", ".png", ".jpg", ".bib", ".def"}):
                paths.add(p)
    if SOURCE not in paths or PANEL not in paths:
        raise ValueError("LaTeX recorder did not observe the current source and generated panel")
    return {p.relative_to(JMS).as_posix(): sha(p) for p in sorted(paths)}


def check_native(out, publication, preview):
    native = json.loads((out / "native_audit.json").read_bytes())
    with (out / "by_seed.csv").open(encoding="utf-8-sig", newline="") as stream:
        events = {(r["case"], r["method"], int(r["seed"])): r["schedule_sha256"]
                  for r in csv.DictReader(stream)}
    native_digests = {(r["case"], r["method"], int(r["seed"])): r["source_schedule_sha256"]
                      for r in native["rows"] if r["valid"]}
    triplets = {(r["case"], r["method"]) for r in publication["moments"]}
    displayed = {(case, method, seed) for case, method in triplets for seed in publication["seeds"]}
    if not triplets or any(key not in events or native_digests.get(key) != events[key] for key in displayed):
        raise ValueError("A displayed triplet lacks three hash-matched event and native-row checks")
    if not preview and (not native["complete"] or native["verified"] != 75 or native["failed"]
                        or len(displayed) != 75 or len(native_digests) != 75):
        raise ValueError("The full Table 4 requires 75 native assignments and independent event replays")
    return len(displayed)


def build(out=OUT, *, preview=False):
    out = Path(out).resolve()
    publication = json.loads((out / "publication.json").read_bytes())
    if not preview and not (publication["complete"] and publication["audited_runs"] == 75
                            and publication["complete_triplets"] == 25):
        raise RuntimeError("All 75 audited endpoints and 25 complete triplets are required for the final Table 4")
    verified = check_native(out, publication, preview)
    if sha(PANEL) != sha(out / "table4_fixed_budget.tex"):
        raise ValueError("Paper and published experiment panels differ")
    target_dir = REV / "preview" if preview else REV
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / PDF.name if preview else PDF
    source_hash, panel_hash, prior = sha(SOURCE), sha(PANEL), sha(target) if target.exists() else None
    scratch = JMS / "output"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="build_table4_", dir=scratch) as temp:
        work = Path(temp).resolve()
        job = "table4_" + uuid.uuid4().hex
        cmd = ["xelatex", "-interaction=nonstopmode", "-halt-on-error", "-file-line-error", "-recorder",
               "-jobname=" + job, "-output-directory=" + str(work), SOURCE.name]
        hashes = None
        for passes in range(1, 5):
            result = subprocess.run(cmd, cwd=JMS, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if result.returncode:
                raise RuntimeError(result.stdout[-3800:].decode("utf8", errors="replace"))
            current = local_inputs(work / (job + ".fls"), work)
            if hashes is not None and hashes != current:
                raise RuntimeError("Manuscript or figure inputs changed during compilation; rerun the build")
            hashes = current
            log = (work / (job + ".log")).read_text(encoding="utf8", errors="replace")
            rerun = re.search(r"Rerun to get (cross-references|outlines) right|Label\(s\) may have changed",
                              log, re.I)
            if passes >= 2 and not rerun:
                break
        issues = [line.strip() for line in log.splitlines() if re.search(
            r"undefined references|undefined citations|undefined on input|multiply defined|Float too large|"
            r"Missing character:|Rerun to get (cross-references|outlines) right|Label\(s\) may have changed|^Overfull ", line, re.I)]
        if issues:
            raise ValueError("Final LaTeX pass: " + "\n".join(issues[:12]))
        pages = labels(work / (job + ".aux"))
        candidate = work / (job + ".pdf")
        report = visual_check(candidate, pages, work)
        if (sha(SOURCE) != source_hash or sha(PANEL) != panel_hash
                or (sha(target) if target.exists() else None) != prior
                or any(sha(JMS / path) != frozen for path, frozen in hashes.items())):
            raise RuntimeError("An input or the destination PDF changed while the build was being checked")
        report.update(displayed_verified_runs=verified, preview=preview, passes=passes,
                      pdf=target.relative_to(JMS).as_posix(), pdf_sha256=sha(candidate), approved_inputs=hashes,
                      panel_png_sha256=sha(work / "table4_page.png"))
        candidate.replace(target)
        (work / "table4_page.png").replace(target_dir / "table4_page.png")
        note = work / "build_report.json"
        note.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
        note.replace(target_dir / "build_report.json")
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUT)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--inspect", nargs=5, metavar=("PDF", "PAGE4", "PAGE5", "PANEL", "PNG"))
    args = parser.parse_args()
    if args.inspect:
        pdf, p4, p5, panel, png = args.inspect
        report = inspect_pdf(Path(pdf), int(p4), int(p5), Path(panel), Path(png))
    else:
        report = build(args.output, preview=args.preview)
    print(json.dumps(report, ensure_ascii=True))
