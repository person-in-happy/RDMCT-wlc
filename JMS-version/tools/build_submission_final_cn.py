"""Build and independently recompile the Chinese manuscript with its inline appendices."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf


PAPER = Path(__file__).resolve().parents[1]
MAIN = Path("JMS_Review_CN.tex")
GRAPHIC_SUFFIXES = {".pdf", ".png", ".jpeg", ".jpg", ".eps", ".mps"}
SEPARATE_DOCUMENT = re.compile(r"(?<![A-Za-z0-9])S[12](?![A-Za-z0-9])|补充(?:材料|说明)|"
                               r"supplement(?:ary|al)\s+(?:materials?|notes?|files?|data|information)|supplementary_", re.I)
PROBLEMS = re.compile(
    r"undefined (?:references?|citations?)|(?:Reference|Citation) .+? undefined|"
    r"multiply.defined|destination with the same identifier|duplicate destination|"
    r"Rerun to get (?:cross-references|outlines) right|Label\(s\) may have changed|"
    r"LaTeX Error:|Missing character: There is no",
    re.IGNORECASE,
)
BUILD_NOTE = """Chinese review copy with appendices, Elsevier CAS double-column format

This source bundle is for reviewing the Chinese manuscript. The journal upload
files for the English manuscript are distributed in JMS_Submission_EN.zip.

Extract the whole ZIP into one directory. From that directory, with XeLaTeX
and latexmk on PATH, build the article and all appendices using one command.

latexmk -norc -r latexmkrc -xelatex -outdir=. JMS_Review_CN.tex

Keep the supplied cas-dc.cls, cas-common.sty, thumbnails/ and figures/ beside
the manuscript. The editable English highlights accompany this Chinese version.
"""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def as_source_text(path):
    return re.sub(r"(?<!\\)%[^\n]*", "", path.read_text(encoding="utf-8-sig"))


def groups(text, start=0):
    """Read consecutive brace groups, preserving nested TeX in titles and labels."""
    values = []
    while start < len(text) and text[start] == "{":
        depth = 1
        end = start + 1
        while end < len(text) and depth:
            char = text[end]
            if char == "\\":
                end += 2
                continue
            depth += (char == "{") - (char == "}")
            end += 1
        if depth:
            raise ValueError(f"Unbalanced TeX argument: {text[start:start+80]}")
        values.append(text[start+1:end-1])
        start = end
    return values


def aux_labels(path):
    labels = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.startswith(r"\newlabel{"):
            continue
        key, body = groups(line, len(r"\newlabel"))[:2]
        fields = groups(body)
        if key in labels:
            raise ValueError(f"{path.name}: repeated label {key}")
        if len(fields) < 4:
            raise ValueError(f"{path.name}: label {key} lacks a hyperlink destination")
        labels[key] = dict(number=fields[0], page=int(fields[1]), destination=fields[3])
    return labels


def compile_tex(folder, rel, clean=False):
    cmd = ["latexmk", "-norc", "-r", "latexmkrc", "-xelatex", "-g", "-interaction=nonstopmode",
           "-halt-on-error", "-file-line-error", "-synctex=1", "-recorder", "-outdir=.", rel.as_posix()]
    env = os.environ.copy()
    for name in ("TEXINPUTS", "BIBINPUTS", "BSTINPUTS"):
        env.pop(name, None)
    env.update(LC_ALL="C", LANG="C")
    run = subprocess.run(cmd, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    console = run.stdout.decode("utf-8", errors="replace")
    if run.returncode:
        raise RuntimeError(f"{rel}: latexmk exited {run.returncode}\n" + "\n".join(console.splitlines()[-45:]))
    base = folder / rel.stem
    for ext in (".aux", ".log", ".fls", ".pdf"):
        if not base.with_suffix(ext).is_file():
            raise FileNotFoundError(base.with_suffix(ext))
    log = base.with_suffix(".log").read_text(encoding="utf-8", errors="replace")
    issues = [s.strip() for s in log.splitlines() if PROBLEMS.search(s)]
    if issues:
        raise ValueError(f"{rel}: final LaTeX diagnostics: {issues}")
    if clean:
        for recorded in recorded_inputs(folder, rel):
            if recorded.is_relative_to(PAPER):
                raise ValueError(f"The external rebuild read from the repository: {recorded}")
    return len(re.findall(r"Run number \d+ of rule 'xelatex'", console))


def recorded_inputs(folder, rel):
    paths = set()
    for line in (folder / rel.with_suffix(".fls").name).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("INPUT "):
            paths.add((folder / Path(line[6:])).resolve())
    return paths


def graphic_files(folder, rel):
    folder = folder.resolve()
    source = as_source_text(folder / rel)
    if re.search(r"\\(?:input|include)\s*\{", source):
        raise ValueError(f"{rel} should contain its own manuscript text")
    paths = [folder]
    for command in re.finditer(r"\\graphicspath\s*(?=\{)", source):
        paths.extend(folder / item for item in groups(groups(source, command.end())[0]))
    names = re.findall(r"\\includegraphics\*?(?:\s*\[[^]]*])?\s*\{([^{}]+)}", source)
    recorded = recorded_inputs(folder, rel)
    files = set()
    for name in set(names):
        possible = {p / name for p in paths}
        if not Path(name).suffix:
            possible = {p.with_suffix(suffix) for p in possible for suffix in GRAPHIC_SUFFIXES}
        hits = {p.resolve() for p in possible if p.is_file() and p.resolve() in recorded}
        if len(hits) != 1:
            raise ValueError(f"{rel}: expected one figure actually read for {name}, found {hits}")
        actual = hits.pop()
        if not actual.is_relative_to(folder / "figures"):
            raise ValueError(f"{rel}: unexpected artwork location {actual}")
        files.add(actual.relative_to(folder))
    return files


def inspect_pdf(folder, rel):
    folder = folder.resolve()
    tex = as_source_text(folder / rel)
    if match := SEPARATE_DOCUMENT.search(tex):
        raise ValueError(f"{rel}: the source still points to a separate document: {match.group()}")
    if re.search(r"\\(?:input|include|externaldocument)\s*(?:\[[^]]*]\s*)?\{", tex):
        raise ValueError(f"{rel}: the manuscript must include its appendices in the same source")
    pdf = folder / rel.with_suffix(".pdf").name
    labels = aux_labels(pdf.with_suffix(".aux"))
    declared = set(re.findall(r"\\label\s*\{([^{}]+)\}", tex))
    references = set(re.findall(r"\\(?:ref|eqref|pageref|autoref|nameref)\*?\s*\{([^{}]+)\}", tex))
    references.update(re.findall(r"\\hyperref\[([^]]+)\]", tex))
    missing = (declared | references) - labels.keys()
    if missing:
        raise ValueError(f"{rel}: labels absent in the compiled document: {sorted(missing)}")
    # Several keys can intentionally reference the same caption (e.g. the two
    # legacy names of the merged notation table). Compare distinct floats.
    for environment in ("table", "figure", "algorithm"):
        numbers, destinations = {}, set()
        pattern = rf"\\begin\{{({environment}\*?)\}}(.*?)\\end\{{\1\}}"
        for floating in re.finditer(pattern, tex, re.S):
            keys = re.findall(r"\\label\s*\{([^{}]+)\}", floating[2])
            entries = {(labels[key]["number"], labels[key]["destination"]) for key in keys}
            for number, destination in entries:
                # The two parts of the notation table have a shared printed
                # number and separate, clickable destinations.
                continuation = (environment == "table"
                                and numbers.get(number) == {"tab:symbol-cn-a"}
                                and set(keys) == {"tab:symbol-cn-b"})
                if (number in numbers and not continuation) or destination in destinations:
                    raise ValueError(f"{rel}: distinct {environment} floats share number or anchor {entries}")
                numbers[number] = set(keys)
                destinations.add(destination)
    with pymupdf.open(pdf) as doc:
        names = doc.resolve_names()
        for target in re.findall(r"\\hypertarget\s*\{([^{}]+)\}", tex):
            if not 0 <= names.get(target, {}).get("page", -1) < len(doc):
                raise ValueError(f"{rel}: missing PDF destination {target}")
        for key in declared | references:
            item = labels[key]
            target = names.get(item["destination"])
            if target is None or target.get("page") != item["page"] - 1:
                raise ValueError(f"{rel}: {key} failed the check against the PDF destination, {item}")
        named_links = set()
        links = 0
        page_text = []
        geometry = []
        for page in doc:
            text = page.get_text()
            if f"Page {page.number+1} of {len(doc)}" not in text:
                raise ValueError(f"{rel}: incorrect printed pagination on page {page.number+1}")
            if re.search(r"\?\?|\[\s*\?(?:\s*[,;]\s*\?)*\s*]", text):
                raise ValueError(f"{rel}: unresolved question mark on page {page.number+1}")
            if match := SEPARATE_DOCUMENT.search(text):
                raise ValueError(f"{rel}: unexpected separate-document wording on page {page.number+1}: {match.group()}")
            page_text.append(text)
            geometry.append(list(page.rect))
            for link in page.get_links():
                if link["kind"] in (pymupdf.LINK_NAMED, pymupdf.LINK_GOTO):
                    name = link.get("nameddest")
                    if (name and name not in names) or not 0 <= link.get("page", -1) < len(doc):
                        raise ValueError(f"{rel}: broken internal PDF link on page {page.number+1}: {link}")
                    links += 1
                    if name:
                        named_links.add(name)
                elif link["kind"] in (pymupdf.LINK_GOTOR, pymupdf.LINK_LAUNCH):
                    raise ValueError(f"{rel}: external file link on page {page.number+1}: {link}")
                elif link["kind"] == pymupdf.LINK_URI:
                    if urlsplit(link["uri"]).scheme.lower() not in ("http", "https", "mailto"):
                        raise ValueError(f"{rel}: unexpected file URI on page {page.number+1}: {link}")
        for key in references:
            if labels[key]["destination"] not in named_links:
                raise ValueError(f"{rel}: reference to {key} produced no active PDF link")
        for key, number in (("alg:rldmct-cn", "1"), ("tab:comparison-cases-cn", "3"),
                            ("tab:mixed-ablation-cn", "4"), ("tab:matched-objectives-cn", "5"),
                            ("tab:scale-review-cn", "6"), ("tab:certified-grid-cn", "A.1")):
            if key not in references or labels[key]["number"] != number:
                raise ValueError(f"Expected linked {key} to have number {number}")
        body, marker, appendix = tex.partition(r"\appendix")
        appendix_items = set(re.findall(r"\\label\{((?:tab|fig):[^{}]+)\}", appendix))
        body_refs = set(re.findall(r"\\ref\{([^{}]+)\}", body))
        if not marker or not appendix_items or appendix_items - body_refs:
            raise ValueError(f"{rel}: expected appendix figures or tables with body references; "
                             f"unreferenced items: {sorted(appendix_items - body_refs)}")
        return dict(pages=len(doc), source_sha256=digest((folder / rel).read_bytes()),
                    pdf_sha256=digest(pdf.read_bytes()), page_text_sha256=[digest(t.encode()) for t in page_text],
                    page_rectangles=geometry, labels=labels, referenced_labels=sorted(references),
                    internal_PDF_links=links, external_file_links=[])


def compile_and_inspect(folder, clean=False):
    passes = compile_tex(folder, MAIN, clean)
    record = inspect_pdf(folder, MAIN)
    record["xelatex_passes"] = passes
    return record


def publish():
    if not shutil.which("latexmk") or not shutil.which("xelatex"):
        raise RuntimeError("Both latexmk and XeLaTeX are required")
    if not (PAPER / "latexmkrc").is_file():
        raise FileNotFoundError(PAPER / "latexmkrc")
    local = compile_and_inspect(PAPER)
    graphics = graphic_files(PAPER, MAIN)
    if len(graphics) != 7:
        raise ValueError(f"Expected the seven published figures, found {sorted(graphics)}")
    relative_files = {Path("latexmkrc"), MAIN, MAIN.with_suffix(".pdf"), *graphics,
                      Path("cas-dc.cls"), Path("cas-common.sty"), Path("thumbnails/cas-email.jpeg"),
                      Path("submission/JMS_CAS_highlights.txt")}
    output = PAPER / "output"
    output.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rldmct_submission_") as work:
        work = Path(work).resolve()
        if work.is_relative_to(PAPER.parent):
            raise ValueError("The clean verification directory must be outside the repository")
        archive = work / "JMS_CN_submission_final.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED) as z:
            for name in sorted(relative_files):
                z.write(PAPER / name, name.as_posix())
            z.writestr("BUILD.txt", BUILD_NOTE)
        external = work / "extracted"
        with ZipFile(archive) as z:
            if bad := z.testzip():
                raise ValueError(f"Archive CRC failure: {bad}")
            z.extractall(external)
            entries = z.namelist()
        (external / MAIN.with_suffix(".pdf")).unlink()
        rebuilt = compile_and_inspect(external, clean=True)
        for field in ("source_sha256", "pages", "page_text_sha256", "page_rectangles", "labels",
                      "referenced_labels", "internal_PDF_links", "external_file_links"):
            if local[field] != rebuilt[field]:
                raise ValueError(f"The clean ZIP build differs from the working copy: {field}")
        if graphic_files(external, MAIN) != graphics:
            raise ValueError("The clean build used different artwork")
        # Move verified bytes across volumes via a temporary file beside the deliverable.
        with tempfile.NamedTemporaryFile(dir=output, suffix=".zip.tmp", delete=False) as temporary:
            stage = Path(temporary.name)
        try:
            shutil.copyfile(archive, stage)
            destination = output / archive.name
            os.replace(stage, destination)
        finally:
            stage.unlink(missing_ok=True)
    pdf = PAPER / MAIN.with_suffix(".pdf")
    mirror = output / "pdf" / pdf.name
    mirror.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pdf, mirror)
    report = dict(zip_file=destination.relative_to(PAPER).as_posix(), zip_sha256=digest(destination.read_bytes()),
                  clean_rebuild="Fresh extraction outside the repository; the manuscript PDF was removed before recompilation.",
                  external_rebuild_matches=True, entries=entries, manuscript=local,
                  clean_rebuild_passes=rebuilt["xelatex_passes"])
    report_path = PAPER / "submission/validation_cn.json"
    temporary = report_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, report_path)
    print(f"{MAIN}: {local['pages']} pages, {len(local['labels'])} labels, {local['internal_PDF_links']} local links")
    print(f"Verified {destination}\nReport {report_path}")


if __name__ == "__main__":
    argparse.ArgumentParser(description=__doc__).parse_args()
    publish()
