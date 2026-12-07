"""Build and verify the synchronized English JMS submission."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

import pymupdf
from PIL import Image, ImageDraw

PAPER = Path(__file__).resolve().parents[1]
BUILD = PAPER / "output/.build_en"
OUT = PAPER / "output/submission"
NAME = "JMS_Submission_EN"
ART = PAPER / "figures/submission_en_current"
DOCUMENTS = ("Cover_Letter.docx", "Highlights.docx", "Declaration_of_Interest.docx",
             "Title_Page.docx", "CRediT_Statement.docx")
GRAPHIC = r"\\includegraphics(?:\[[^]]*\])?\{([^}]+)\}"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compile_tex(source, out):
    out.mkdir(parents=True, exist_ok=True)
    # Separate the build from any editor session compiling the same file.
    job = source.stem + "_cas_dc"
    for i in range(3):
        run = subprocess.run(["pdflatex", "-interaction=nonstopmode", "-halt-on-error", "-file-line-error",
                              "-jobname=" + job, "-output-directory=" + str(out), source.name],
                             cwd=source.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (out / f"pass{i+1}.txt").write_bytes(run.stdout)
        if run.returncode:
            raise RuntimeError(run.stdout[-4000:].decode("utf-8", errors="replace"))
    log = (out / (job + ".log")).read_text("utf-8", errors="replace")
    issues = ("Overfull", "undefined references", "undefined on input", "Float too large",
              "Missing character", "multiply defined", "balance Warning", "multiply-defined")
    bad = [line for line in log.splitlines() if any(message in line for message in issues)]
    if bad:
        raise RuntimeError("\n".join(bad))
    stable = out / (source.stem + ".pdf")
    shutil.copyfile(out / (job + ".pdf"), stable)
    return stable, [line for line in log.splitlines() if "Warning" in line]


def numeric_panels(table):
    """Read every booktabs panel, ignoring column/row layout commands and header wraps."""
    panels = []
    for content in re.findall(r"\\toprule(.*?)\\bottomrule", table, re.S):
        header, data = content.split(r"\midrule", 1)
        # Gap settings are numeric data in the header of the 42-instance grid.
        thresholds = re.findall(r"\(([\d.]+)\\%,\s*([\d.]+)\\%\)", header)
        rows = []
        for line in data.splitlines():
            if "&" not in line:
                case = re.fullmatch(r"\\multicolumn\{\d+\}\{c\}\{([A-G]\d+)\}.*", line.strip())
                if case:
                    rows.append((case[1],))
                continue
            line = re.sub(r"\\multirow(?:\[[^]]*\])?\{\d+\}\{\*\}\{([^}]+)\}", r"\1", line)
            line = re.sub(r"\\(?:addlinespace|midrule)(?:\[[^]]*\])?", "", line)
            line = line.replace(r"\,", "").replace("--", "-")
            cells = []
            for value in line.split("&"):
                value = value.strip().removesuffix(r"\\").strip()
                if re.fullmatch(r"[-—–]+", value):
                    cells.append(("missing",))
                    continue
                # Numbers, instance IDs, significance markers and signs belong
                # to their original cells. Hyphenated closed ranges retain both ends.
                tokens = re.findall(r"[A-G][1-6](?!\d)|-?\d+(?:\.\d+)?|\\(?:dagger|pm|%)", value)
                cells.append(tuple(tokens))
            rows.append(tuple(cells))
        if not rows:
            raise ValueError("No data rows in a result-table panel")
        panels.append((thresholds, rows))
    if not panels:
        raise ValueError("No result-table panels found")
    return panels


def math_text(value):
    value = value.replace(r"\text{其余情形}", r"\text{otherwise}")
    # These are only line/column arrangements or typographic spacing.
    value = re.sub(r"\\(?:begin|end)\{(?:aligned|split|gathered|multlined)\}", "", value)
    value = re.sub(r"\\\\(?:\[[^]]*\])?|&|\\(?:qquad|quad|[!;,])", "", value)
    return re.sub(r"\s+", "", value)


def verify_translation(chinese, english):
    from assemble_submission_en import environments
    labels = lambda t: re.findall(r"\\label\{([^}]+)\}", t)
    if set(labels(chinese)) != set(labels(english)) or len(labels(english)) != len(set(labels(english))):
        raise ValueError("The synchronized manuscript must preserve all unique source labels")
    refs = lambda t: set(re.findall(r"\\(?:eqref|ref)\{([^}]+)\}", t))
    if refs(chinese) - refs(english) or refs(english) - set(labels(english)):
        raise ValueError("Missing or unresolved manuscript cross-reference")
    cn_equations, en_equations = [environments(t, "equation") for t in (chinese, english)]
    if cn_equations.keys() != en_equations.keys():
        raise ValueError("The manuscripts have different equation labels")
    for label, source in cn_equations.items():
        if math_text(source) != math_text(en_equations[label]):
            raise ValueError(f"Equation differs from the Chinese source: {label}")
    displays = lambda t: [math_text(x) for x in re.findall(r"(?<!\\)\\\[(.*?)\\\]", t, re.S)]
    if displays(chinese) != displays(english):
        raise ValueError("An unnumbered display differs from the Chinese source")
    cn_tables, en_tables = [environments(t, "table") for t in (chinese, english)]
    if list(cn_tables) != list(en_tables):
        raise ValueError("Table identifiers or ordering differ")
    panel_rows = {}
    for label, source in cn_tables.items():
        if label.startswith("tab:symbol"):
            continue
        cn_panels, en_panels = numeric_panels(source), numeric_panels(en_tables[label])
        if cn_panels != en_panels:
            for index, (left, right) in enumerate(zip(cn_panels, en_panels), 1):
                if left[0] != right[0]:
                    raise ValueError(f"{label}, panel {index}: differing threshold headers")
                for row_no, (a, b) in enumerate(zip(left[1], right[1]), 1):
                    if a != b:
                        raise ValueError(f"{label}, panel {index}, row {row_no}: {a} != {b}")
            raise ValueError(f"{label}: differing panel or row counts")
        panel_rows[label] = [len(data) for _, data in en_panels]
    cites = lambda t: [key.strip() for group in re.findall(r"\\cite[a-z]*\{([^}]+)\}", t)
                       for key in group.split(",")]
    bib = lambda t: re.findall(r"\\bibitem\{([^}]+)\}", t)
    if cites(chinese) != cites(english) or bib(chinese) != bib(english):
        raise ValueError("Citations or bibliography differ from the Chinese source")
    if list(dict.fromkeys(cites(english))) != bib(english):
        raise ValueError("English references must be numbered by first citation")
    authors = lambda t: re.findall(r"\\author(?:\[[^]]*\])?\{([^}]+)\}", t)
    if not authors(chinese) or authors(chinese) != authors(english):
        raise ValueError("Author names/order differ from the Chinese submission")
    return {"identical_equations": len(cn_equations), "identical_unnumbered_displays": len(displays(chinese)),
            "identical_numeric_result_tables": len(panel_rows), "numeric_rows_by_panel": panel_rows,
            "first_citation_order_verified": True, "author_order_verified": authors(english),
            "source_labels": len(labels(english))}


def verify_sources():
    english = (PAPER / (NAME + ".tex")).read_text("utf-8")
    chinese = (PAPER / "JMS_Review_CN.tex").read_text("utf-8")
    report = verify_translation(chinese, english)
    manifest = json.loads((ART / "manifest.json").read_text("utf-8"))
    english_assets = [name + ".pdf" for name in re.findall(GRAPHIC, english)]
    if len(english_assets) != len(re.findall(GRAPHIC, chinese)):
        raise ValueError("The English and Chinese manuscripts include different numbers of artwork files")
    if [x["asset"] for x in manifest] != english_assets:
        raise ValueError("English figure order does not match the artwork manifest")
    schedules = json.loads((PAPER / "figures/gantt_20261126/manifest.json").read_text("utf-8"))
    by_size = {x["n"]: x for x in schedules}
    if list(by_size) != [x["n"] for x in manifest if "n" in x]:
        raise ValueError("Gantt charts do not match the batch sizes in the Chinese manuscript")
    for row in manifest:
        if sha(ART / row["asset"]) != row["sha256"] or sha(PAPER / row["source"]) != row["source_sha256"]:
            raise ValueError(f"Artwork fingerprint differs: {row['asset']}")
        if "n" not in row:
            continue
        schedule = by_size[row["n"]]
        if schedule["chart_sha256"] != row["source_sha256"]:
            raise ValueError(f"Chinese chart differs for batch size {row['n']}")
        for key in ("cmax", "equipment_end", "intervals"):
            if schedule[key] != row[key]:
                raise ValueError(f"Schedule field {key} differs for batch size {row['n']}")
        for original, translated in (("source", "schedule"), ("certificate", "certificate")):
            if (row[translated] != schedule[original]
                    or row[translated + "_sha256"] != schedule[original + "_sha256"]
                    or sha(PAPER / row[translated]) != row[translated + "_sha256"]):
                raise ValueError(f"Invalid {translated} for batch size {row['n']}")
    report["artwork_sha256_verified"] = [r["asset"] for r in manifest]
    report["english_body_sha256"] = sha(PAPER / "submission/manuscript_body_en.tex")
    return report

def render(pdf):
    out=BUILD/'rendered';out.mkdir(parents=True,exist_ok=True)
    doc=pymupdf.open(pdf);contact=Image.new('RGB',(1280,460*((len(doc)+3)//4)),'#dddddd');draw=ImageDraw.Draw(contact);extents=[]
    for path in out.glob('page-*.png'):
        match=re.fullmatch(r'page-(\d+)\.png',path.name)
        if match and int(match[1])>len(doc):path.unlink()
    for i,page in enumerate(doc):
        pix=page.get_pixmap(matrix=pymupdf.Matrix(1.5,1.5),alpha=False);pix.save(out/f'page-{i+1:02}.png')
        im=Image.frombytes('RGB',(pix.width,pix.height),pix.samples);im.thumbnail((310,438))
        x=(i%4)*320+5;y=(i//4)*460+18;contact.paste(im,(x,y));draw.text((x,y-15),str(i+1),fill='black')
        blocks=[b[:4] for b in page.get_text('blocks') if b[1]<page.rect.height-50]
        extents.append({'page':i+1,'text_characters':len(page.get_text()),'content_bottom':max((b[3] for b in blocks),default=0)})
    contact.save(out/'contact.png')
    return {'pages':len(doc),'page_text_extents':extents,'rendering':'PyMuPDF 1.5x; all-page contact sheet and full-page PNGs'}

def native_word_render():
    import win32com.client
    out=BUILD/'docx';out.mkdir(parents=True,exist_ok=True)
    app=win32com.client.DispatchEx('Word.Application');app.Visible=False;app.DisplayAlerts=0;checks=[]
    try:
        for path in (OUT / name for name in DOCUMENTS):
            doc=app.Documents.Open(str(path),ReadOnly=True,AddToRecentFiles=False,Visible=False)
            target=out/(path.stem+'.pdf');doc.ExportAsFixedFormat(str(target),17);doc.Close(False)
            pdf=pymupdf.open(target);assert len(pdf)>=1,(path.name,len(pdf))
            for i,page in enumerate(pdf):page.get_pixmap(matrix=pymupdf.Matrix(1.5,1.5),alpha=False).save(out/f'{path.stem}-{i+1}.png')
            checks.append({'file':path.name,'pages':len(pdf)})
    finally:app.Quit()
    (out/'render_checks.json').write_text(json.dumps(checks,indent=2)+'\n','utf-8')
    return checks

UPLOAD_GUIDE = """Journal of Manufacturing Systems | Research article

The English manuscript PDF contains the article, the mixed-instance supply configurations in the experimental settings (Table 3), the appendix on the two-stage gap thresholds (Table A.1), the reference list and author declarations.

For the editable manuscript, upload JMS_LaTeX_Source.zip as the LaTeX source. It includes the manuscript, the Elsevier CAS double-column class and style, and all vector artwork files. Extract the files into a single directory and run pdfLaTeX three times on JMS_Submission_EN.tex. The references are embedded in the manuscript.

There is one vector PDF for each numbered figure. The individual artwork files are also available at the top level if the submission system requests them separately.

Cover_Letter.docx, Highlights.docx, Declaration_of_Interest.docx, Title_Page.docx and CRediT_Statement.docx are editable submission documents. Submission_Metadata.txt records the title, authors, correspondence details, abstract and keywords for entry in the submission system.

The supplied declaration records the statement in the manuscript. At submission, complete Elsevier's declarations tool and upload the Word document it generates, as specified on page 5 of the journal's Guide for Authors. The submitting author selects the print color preference in the submission system.
"""


def pdf_signature(path):
    with pymupdf.open(path) as doc:
        pages = []
        for page in doc:
            text = page.get_text()
            if not text.strip() or re.search(r"\?\?|\[\s*\?(?:\s*,\s*\?)*\s*\]", text):
                raise ValueError(f"Blank page or unresolved reference: {path.name}, page {page.number + 1}")
            links = [(link["kind"], link.get("page"), link.get("uri"), link.get("nameddest"))
                     for link in page.get_links()]
            pages.append((page.rect, text, links))
        return pages


def verify_attachments():
    from xml.etree import ElementTree
    manuscript = (PAPER / (NAME + ".tex")).read_text("utf-8")
    names = re.findall(r"\\author(?:\[[^]]*\])?\{([^}]+)\}", manuscript)
    metadata = json.loads((PAPER / "submission/submission_metadata.json").read_text("utf-8"))
    if [f"{a['given_name']} {a['family_name']}" for a in metadata["authors"]] != names:
        raise ValueError("Editable document metadata do not match the manuscript authors")
    text_metadata = (OUT / "Submission_Metadata.txt").read_text("utf-8")
    if metadata["title"] not in text_metadata or any(n not in text_metadata for n in names):
        raise ValueError("The upload metadata do not match the article")
    abstract = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", manuscript, re.S)[1].strip()
    # Match the plain-text conversion used by build_submission_documents.
    abstract = (abstract.replace(r"$4\times1$", "4 × 1").replace(r"$2\times2$", "2 × 2")
                .replace("~", " ").replace(r"\%", "%"))
    if metadata["abstract"] != abstract or f"\nABSTRACT\n{abstract}\n" not in text_metadata:
        raise ValueError("The upload abstract differs from the manuscript")
    for name in DOCUMENTS:
        with zipfile.ZipFile(OUT / name) as archive:
            if archive.testzip():
                raise ValueError(f"Invalid Word file: {name}")
            root = ElementTree.fromstring(archive.read("word/document.xml"))
            paragraphs = ["".join(n.text or "" for n in p.findall(".//{*}t")) for p in root.findall(".//{*}p")]
            body = "\n".join(paragraphs)
            if name in ("Title_Page.docx", "CRediT_Statement.docx") and any(n not in body for n in names):
                raise ValueError(f"Author list incomplete: {name}")
            if name == "Highlights.docx" and any(line not in body for line in metadata["highlights"]):
                raise ValueError("Editable highlights differ from submission metadata")


def package(pdf, *, rebuild_supplement=None):
    """Verify the source archive in an empty directory before publishing the upload ZIP.

    rebuild_supplement is accepted for older build callers. The present article
    includes its supporting tables in the article and its appendix.
    """
    verify_attachments()
    OUT.mkdir(parents=True, exist_ok=True)
    text = (PAPER / (NAME + ".tex")).read_text("utf-8")
    flat, count = re.subn(r"\\graphicspath\{\{[^}]+\}\}", lambda _: r"\graphicspath{{./}}", text)
    if count != 1:
        raise ValueError("Expected one artwork search path in the English submission")
    assets = [stem + ".pdf" for stem in re.findall(GRAPHIC, text)]
    if len(assets) != len(set(assets)):
        raise ValueError("Each upload figure must have its own filename")
    source_name = "JMS_LaTeX_Source.zip"
    pdf_name = NAME + ".pdf"
    names = [pdf_name, source_name, *DOCUMENTS, "Submission_Metadata.txt", "UPLOAD_README.txt", *assets]
    with tempfile.TemporaryDirectory(prefix="jms_submission_en_") as work:
        work = Path(work)
        stage = work / "upload"
        stage.mkdir()
        archive = stage / source_name
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as source:
            source.writestr(NAME + ".tex", flat)
            for name in ("cas-dc.cls", "cas-common.sty"):
                source.write(PAPER / name, name)
            for asset in assets:
                source.write(ART / asset, asset)
        clean = work / "clean"
        clean.mkdir()
        with zipfile.ZipFile(archive) as source:
            if source.testzip():
                raise ValueError("LaTeX source ZIP failed its integrity check")
            source.extractall(clean)
            source_members = source.namelist()
        rebuilt, _ = compile_tex(clean / (NAME + ".tex"), clean)
        if pdf_signature(pdf) != pdf_signature(rebuilt):
            raise ValueError("The clean build differs in page geometry, text or link destinations")
        shutil.copyfile(pdf, stage / pdf_name)
        (stage / "UPLOAD_README.txt").write_text(UPLOAD_GUIDE, encoding="utf-8")
        for name in (*DOCUMENTS, "Submission_Metadata.txt"):
            shutil.copyfile(OUT / name, stage / name)
        for name in assets:
            shutil.copyfile(ART / name, stage / name)
        bundle = stage / (NAME + ".zip")
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as submission:
            for name in names:
                submission.write(stage / name, name)
        with zipfile.ZipFile(bundle) as submission:
            if submission.testzip() or set(submission.namelist()) != set(names):
                raise ValueError("Invalid upload ZIP")
        # Keep the previous final ZIP available if compilation or verification fails.
        for name in [pdf_name, source_name, "UPLOAD_README.txt", *assets, bundle.name]:
            with tempfile.NamedTemporaryFile(dir=OUT, suffix=".tmp", delete=False) as tmp:
                temporary = Path(tmp.name)
            try:
                shutil.copyfile(stage / name, temporary)
                temporary.replace(OUT / name)
            finally:
                temporary.unlink(missing_ok=True)
    return {"source_archive_files": len(source_members), "cas_class": "cas-dc",
            "independent_rebuild_identical": True, "submission_archive_files": len(names),
            "sha256": {n: sha(OUT / n) for n in names}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--render-docx", action="store_true")
    parser.add_argument("--document-python", default=sys.executable)
    parser.add_argument("--skip-document-build", action="store_true")
    args = parser.parse_args()
    from assemble_submission_en import main as assemble
    assemble()
    report = verify_sources()
    if not args.skip_document_build:
        subprocess.run([args.document_python, "-X", "utf8", str(Path(__file__).with_name("build_submission_documents.py"))],
                       check=True)
    pdf, warnings = compile_tex(PAPER / (NAME + ".tex"), BUILD)
    report.update(render(pdf))
    report["latex_warnings"] = warnings
    if args.render_docx:
        report["word_documents"] = native_word_render()
    report["packaging"] = package(pdf)
    for target in (PAPER / (NAME + ".pdf"), PAPER / "output/pdf" / (NAME + ".pdf")):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pdf, target)
    report["english_source_sha256"] = sha(PAPER / (NAME + ".tex"))
    report["english_pdf_sha256"] = sha(pdf)
    (PAPER / "submission/validation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("pages", "identical_equations", "identical_numeric_result_tables", "latex_warnings")}, indent=2))
    print("Verified the English manuscript, clean CAS source, vector figures and editable submission attachments.")


if __name__ == "__main__":
    main()
