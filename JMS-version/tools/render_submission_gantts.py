"""Build the seven current bilingual figures, including the three validated schedules."""
import json
import math
import os
from collections import Counter
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import pymupdf

import render_submission_figures_en as english
from current_defaults_swimlane import build
from render_huber_gantt_cn import LEGEND_LABELS, draw, plt, read, sha
from render_revision_figures import ORIGINAL, REVISION, center_aligner

PAPER = Path(__file__).resolve().parents[1]
EXPERIMENT = PAPER / "results/chamber_wait_20261126"
OUTPUT = PAPER / "figures/gantt_20261126"
CURRENT = PAPER / "figures/submission_en_current"
MIRROR = PAPER.parent / "cie/products/figures_current"
SCHEDULES = {
    4: EXPERIMENT / "holding_tiebreak/n4/schedule.json",
    16: EXPERIMENT / "holding_tiebreak/n16/schedule.json",
    75: EXPERIMENT / "n75_first_parallel_sync/result.json",
}
sys.path.insert(0, str(PAPER / "experiments/square_residence_20261125"))
from score import metrics

LABELS = LEGEND_LABELS | {
    "ATR取片": "ATR取出", "ATR放片": "ATR放入", "VTR取放": "VTR取出/放入",
    "承片等待": "持片等待", "腔室加工": "工艺加工",
}


def render_schedule(n, source, number):
    certificate = source.with_name("evidence.json")
    proof = read(certificate)
    data = read(source)
    assert sha(source) == proof["schedule_sha256"]
    assert proof["original_rows_valid"] and proof["physical_validation"]["valid"]
    assert n == sum(w["product"] for w in data["jobs"])
    # build checks coverage of every explicit event and overlap on each display lane.
    _, bars, _, _ = build(data)
    measured = metrics(data)
    release = max(bar["end"] for bar in bars)
    for key, value in (("cmax", measured["cmax"]), ("secondary", measured["secondary"]),
                       ("equipment_release", release)):
        assert math.isclose(value, proof["after"][key], abs_tol=1e-5), (n, key, value)
    summary = {
        "n": n, "source": source.relative_to(PAPER).as_posix(), "source_sha256": sha(source),
        "certificate": certificate.relative_to(PAPER).as_posix(), "certificate_sha256": sha(certificate),
        "cmax": measured["cmax"], "equipment_end": release, "secondary": measured["secondary"],
    }
    record = {"summary": summary, "replay": proof["physical_validation"], "display": {"intervals": len(bars)}}
    target = OUTPUT / f"fig_schedule_n{n}_square_cn.pdf"
    result = draw(record, target=target, legend_labels=LABELS, terminal_labels=("末片回片", "设备释放"),
                  full_width=True)
    translated = {key: english.ACTIONS.get(label, label) for key, label in LABELS.items()}
    translated.update({key: english.ACTIONS[key] for key in ("4×1加工", "2×2加工", "清洁")})
    english_chart = draw(record, target=CURRENT / f"Figure{number}.pdf", full_width=True,
                         legend_labels=translated, terminal_labels=("Return", "Release"),
                         lane_labels=english.LANES, axis_labels=("Time (s)", "Resource"))
    assert all(label.isascii() or "×" in label for row in english_chart["legend_rows"] for label in row)
    result["metrics"] = measured
    return result, english_chart


def topology(source, target):
    """Rearrange the existing vector legend without changing typefaces, strokes or arrowheads."""
    drawing = source.read_bytes()
    with pymupdf.open(stream=drawing, filetype="pdf") as src:
        width = src[0].rect.width
        original_spans = [span for span, _ in english.spans(src[0])]
        labels = sorted((span for span in original_spans if span["bbox"][1] > 146),
                        key=lambda span: (round(span["bbox"][1]), span["bbox"][0]))
    assert len(labels) in (4, 5)
    # Each symbol and its lettering are independent original vector fragments.
    # Space the four route keys in reading order; reserve row two for the escort note.
    text_rects = [pymupdf.Rect(span["bbox"]) + (-.18, -.18, .18, .18) for span in labels]
    symbol_rects = [pymupdf.Rect(x, y - 2.35, x + 12.2, y + 2.35)
                    for y in (151.10, 157.81) for x in (13.85, 102.70)]
    if len(labels) == 5:
        symbol_rects.append(pymupdf.Rect(4.50, 163.4, 11.55, 168.3))
    widths = [s.width + 1.6 + t.width for s, t in zip(symbol_rects, text_rects)]
    gap = min(8.0, (width - 3 - sum(widths[:4])) / 3)
    assert gap >= 1.25
    with pymupdf.open(stream=drawing, filetype="pdf") as original, pymupdf.open() as out:
        page = out.new_page(width=width, height=155.2 if len(labels) == 4 else 163.5)

        def place(rect, left, top):
            dest = pymupdf.Rect(left, top, left + rect.width, top + rect.height)
            page.show_pdf_page(dest, original, 0, clip=rect)

        place(pymupdf.Rect(0, 0, width, 146), 0, 0)
        left = (width - sum(widths[:4]) - gap * 3) / 2
        for i, (symbol, label) in enumerate(zip(symbol_rects, text_rects)):
            center = 150.7 if i < 4 else 158.5
            if i == 4:
                left = (width - widths[i]) / 2
            place(symbol, left, center - symbol.height / 2)
            place(label, left + symbol.width + 1.6, center - label.height / 2)
            left += widths[i] + gap
        new_spans = [span for span, _ in english.spans(page)]
        assert Counter(span["text"] for span in new_spans) == Counter(span["text"] for span in original_spans)
        assert all(page.rect.contains(pymupdf.Rect(span["bbox"])) for span in new_spans)
        def body_labels(items):
            return Counter((span["text"], tuple(round(v, 2) for v in span["bbox"]))
                           for span in items if span["bbox"][1] < 146)

        assert body_labels(new_spans) == body_labels(original_spans)
        out.save(target, garbage=4, deflate=True, no_new_id=True)


def main():
    os.environ["SOURCE_DATE_EPOCH"] = "0"
    plt.rcParams.update({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
                         "axes.unicode_minus": False, "pdf.fonttype": 42})
    OUTPUT.mkdir(exist_ok=True)
    CURRENT.mkdir(exist_ok=True)
    MIRROR.mkdir(exist_ok=True)
    sources = []
    with TemporaryDirectory() as temp:
        for i, name in enumerate(("fig_system_pjob_cn.pdf", "fig_single_source_pjob_cn.pdf"), 1):
            corrected = Path(temp) / name
            center_aligner(ORIGINAL / name, corrected)
            topology(corrected, REVISION / name)
            topology(english.OUTPUT / f"Figure{i}.pdf", CURRENT / f"Figure{i}.pdf")
            sources.append(REVISION / name)
    for i, original, name in ((3, 3, "fig_chain_cn_nature.pdf"), (4, 5, "fig_parallel_cn_nature.pdf")):
        shutil.copyfile(english.OUTPUT / f"Figure{original}.pdf", CURRENT / f"Figure{i}.pdf")
        sources.append(english.COMPACT / name)
    charts, bilingual = [], []
    for number, (n, source) in enumerate(SCHEDULES.items(), 5):
        chart, translated = render_schedule(n, source, number)
        charts.append(chart)
        bilingual.append(translated)
        sources.append(OUTPUT / chart["chart"])
    (OUTPUT / "manifest.json").write_text(json.dumps(charts, ensure_ascii=False, indent=2) + "\n", "utf-8")
    manifest = []
    for number, source in enumerate(sources, 1):
        asset = CURRENT / f"Figure{number}.pdf"
        entry = dict(asset=asset.name, source=source.relative_to(PAPER).as_posix(),
                     source_sha256=sha(source), sha256=sha(asset))
        if number >= 5:
            chart = bilingual[number - 5]
            entry.update(schedule=chart["source"], schedule_sha256=chart["source_sha256"])
            entry.update({k: chart[k] for k in ("n", "certificate", "certificate_sha256", "cmax",
                          "equipment_end", "secondary", "intervals", "events", "legend_rows", "figure_size_inches")})
        manifest.append(entry)
        for item in (asset, source):
            shutil.copyfile(item, MIRROR / item.name)
    (CURRENT / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", "utf-8")


if __name__ == "__main__":
    main()
