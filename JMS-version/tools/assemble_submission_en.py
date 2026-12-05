"""Assemble the English manuscript from its own reviewed text and references."""
from pathlib import Path
import hashlib
import json
import re

PAPER = Path(__file__).resolve().parents[1]
BODY = PAPER / "submission/manuscript_body_en.tex"
FRAME = PAPER / "submission/manuscript_frame_en.tex"


def environments(source, kind):
    pattern = r"\\begin\{" + kind + r"\*?\}.*?\\end\{" + kind + r"\*?\}"
    return {re.search(r"\\label\{([^}]+)\}", m[0])[1]: m[0]
            for m in re.finditer(pattern, source, re.S)}


def main():
    body = BODY.read_text(encoding="utf-8")
    frame = FRAME.read_text(encoding="utf-8")
    keys = list(dict.fromkeys(k for group in re.findall(r"\\citep\{([^}]+)\}", body) for k in group.split(",")))
    if keys != re.findall(r"\\bibitem\{([^}]+)\}", frame):
        raise ValueError("Order the English bibliography by first citation in the English body.")
    target = PAPER / "JMS_Submission_EN.tex"
    manuscript = frame.replace(r"\input{submission/manuscript_body_en}", body.strip())
    assert not re.search(r"[\u4e00-\u9fff]|@@|\{\{(?:EQ|TABLE|FIG):", manuscript)
    target.write_text(manuscript, encoding="utf-8")
    abstract = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", manuscript, re.S)[1]
    words = len(abstract.replace("~", " ").split())
    assert words <= 250
    report = {"english_body_sha256": hashlib.sha256(BODY.read_bytes()).hexdigest(),
              "english_source_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
              "equations": len(environments(body, "equation")), "tables": len(environments(body, "table")),
              "figures": len(environments(body, "figure")), "figure_assets": body.count(r"\includegraphics"),
              "bibliography_items": len(keys), "abstract_word_count": words}
    (PAPER / "submission/translation_checks.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
