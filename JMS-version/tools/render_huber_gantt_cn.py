"""Render the three single-column Gantt charts from their validated schedule records."""

from collections import defaultdict
from itertools import combinations
import gzip
import json
import os
from pathlib import Path

from matplotlib.patches import Patch
from matplotlib.font_manager import FontProperties
from matplotlib.transforms import Bbox

from render_journal_schedule_examples import LEGEND, LEGEND_LABELS, STYLE, build, cycle_label, plt, read, sha


JMS = Path(__file__).resolve().parents[1]
ARCHIVE = JMS / "results/gantt_huber_comparison_20261125"
OUTPUT = JMS / "figures/huber_gantt_20261125"


def time_axis(ax, finish, release, step, terminal_labels=("完工", "释放"), axis_labels=("时间 / s", "资源")):
    """Anchor labels to actual times; give the two nearby terminal ticks separate rows."""
    ax.set_xlim(0, release * 1.035)
    ax.tick_params(axis="x", labelsize=7.2, width=.7, length=3, pad=2.5)
    ax.tick_params(axis="y", length=0, pad=4)
    ax.grid(axis="x", color="#E0E3E8", lw=.55)
    ax.set_axisbelow(True)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.spines["bottom"].set_linewidth(.8)
    axis_trace = ax.get_xaxis_transform()
    labels = []
    for t, name, style, color, offset in (
        (finish, terminal_labels[0], "--", "#222222", 5.5),
        (release, terminal_labels[1], ":", "#5C5C5C", 15.5),
    ):
        ax.axvline(t, color=color, ls=style, lw=.8, zorder=3)
        ax.annotate("", xy=(t, 0), xycoords=axis_trace, xytext=(0, -offset + 1.6),
                    textcoords="offset points", annotation_clip=False,
                    arrowprops={"arrowstyle": "-", "color": color, "lw": .65,
                                "linestyle": style, "shrinkA": 0, "shrinkB": 0})
        labels.append(ax.annotate(f"{name} {t:g}", xy=(t, 0), xycoords=axis_trace,
                                  xytext=(0, -offset), textcoords="offset points",
                                  ha="right", va="top", fontsize=6.6, color=color))
    labels.append(ax.annotate(axis_labels[0], xy=(0, 0), xycoords="axes fraction",
                              xytext=(-8, -5.1), textcoords="offset points",
                              ha="right", va="top", fontsize=7.4))
    labels.append(ax.annotate(axis_labels[1], xy=(0, 1), xycoords="axes fraction",
                              xytext=(-4, 1.6), textcoords="offset points",
                              ha="right", va="bottom", fontsize=7.4))
    regular = list(range(0, int(release) + 1, step))
    ax.set_xticks(regular)
    fig = ax.get_figure()
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    occupied = labels[0].get_window_extent(renderer).padded(2)
    ax.set_xticks([t for t, text in zip(regular, ax.get_xticklabels())
                   if not occupied.overlaps(text.get_window_extent(renderer))])
    return labels


def legend_rows(fig, handles, fontsize):
    """Pack the ordered keys into rows at their measured label widths."""
    renderer = fig.canvas.get_renderer()
    points = renderer.points_to_pixels(1)
    font = FontProperties(size=fontsize)
    rows, width = [[]], 0
    for handle in handles:
        label_width = renderer.get_text_width_height_descent(handle.get_label(), font, False)[0] / points
        entry_width = label_width + (1 + .35) * fontsize
        gap = .9 * fontsize if rows[-1] else 0
        if width + gap + entry_width > fig.get_figwidth() * 72 - 6 and rows[-1]:
            rows.append([])
            width, gap = 0, 0
        rows[-1].append(handle)
        width += gap + entry_width
    return rows


def draw(record, *, target=None, legend_labels=None, terminal_labels=("完工", "释放"), label_cycle=cycle_label,
         full_width=False, lane_labels=None, axis_labels=("时间 / s", "资源")):
    info = record["summary"]
    source, certificate = (JMS / info[key] for key in ("source", "certificate"))
    assert sha(source) == info["source_sha256"] and sha(certificate) == info["certificate_sha256"]
    data = json.loads(gzip.decompress(source.read_bytes())) if source.suffix == ".gz" else read(source)
    lanes, bars, _, _ = build(data)
    finish = max(j["loan_end"] for j in data["jobs"] if j["product"])
    release = max(bar["end"] for bar in bars)
    assert (finish, release) == (info["cmax"], info["equipment_end"])
    assert record["replay"]["valid"] and len(bars) == record["display"]["intervals"]
    n = info["n"]
    colors = dict(STYLE)
    legend = list(LEGEND)
    spans = defaultdict(list)
    batches = defaultdict(list)
    for cycle in data["cycles"]:
        batches[f"旋转腔 CH{cycle['chamber']}"].append(cycle)
    if n == 75:
        colors.update({"4×1加工": STYLE["腔室加工"], "2×2加工": "#DB8970"})
        position = legend.index("腔室加工")
        legend[position:position + 1] = ["4×1加工", "2×2加工"]
        legend.append("清洁")
    for bar in bars:
        action, lane = bar["action"], bar["lane"]
        if n == 75 and action == "腔室加工":
            cycle, = [c for c in batches[lane] if c["start"] <= bar["start"] and bar["end"] <= c["end"]]
            action = cycle["mode"].replace("x", "×") + "加工"
        spans[lane, action].append((bar["start"], bar["end"] - bar["start"]))
    assert {k[1] for k in spans} <= set(legend)

    if legend_labels is None:
        legend_labels = LEGEND_LABELS
    handles = [Patch(facecolor=colors[action], label=legend_labels.get(action, action)) for action in legend]
    width = 6.5 if full_width else 3.55
    fig, ax = plt.subplots(figsize=(width, 3))
    rows = legend_rows(fig, handles, 7.2) if full_width else []
    bottom = (.40 + .155 * len(rows)) if full_width else 1.10
    height = len(lanes) * (.156 if full_width else .21) + bottom + .18
    fig.set_size_inches(width, height)
    fig.subplots_adjust(left=.133 if full_width else .23, right=.985, bottom=bottom / height, top=1 - .18 / height)
    interior = []
    for y, lane in enumerate(lanes):
        ax.axhspan(y - .45, y + .45, color="#F7F8FA" if y % 2 == 0 else "white", zorder=0)
        ax.axhline(y + .5, color="#DFE2E6", lw=.45, zorder=0)
        for action in legend:
            if (lane, action) in spans:
                ax.broken_barh(spans[lane, action], (y - .34, .68), facecolors=colors[action],
                               edgecolors="none" if n == 75 else "white", linewidth=.08, zorder=2)
        if n != 75:
            for cycle in batches[lane]:
                artist = ax.text((cycle["start"] + cycle["end"]) / 2, y, label_cycle(cycle, data, False),
                                 color="white", fontsize=7.1, ha="center", va="center", zorder=5)
                interior.append((artist, cycle["start"], cycle["end"]))
    names = ["真空辅助库 VS" if s == "VS" else s for s in lanes]
    ax.set_yticks(range(len(lanes)), [(lane_labels or {}).get(name, name) for name in names], fontsize=7.5)
    ax.set_ylim(len(lanes) - .5, -.5)
    labels = time_axis(ax, finish, release, {4: 100, 16: 200, 75: 1000}[n], terminal_labels, axis_labels)
    if full_width:
        keys = [fig.legend(handles=row, loc="lower center", bbox_to_anchor=(.5, (.02 + .155 * i) / height),
                           ncol=len(row), frameon=False, fontsize=7.2, columnspacing=.9, handlelength=1,
                           handletextpad=.35, borderpad=0, borderaxespad=0)
                for i, row in enumerate(reversed(rows))]
    else:
        keys = [fig.legend(handles=handles, loc="lower center", bbox_to_anchor=(.51, .035 / height),
                           ncol=4, frameon=False, fontsize=7.2, columnspacing=.85, handlelength=1.2,
                           handletextpad=.5, labelspacing=.4, borderpad=.2, borderaxespad=0)]
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    layout = [t.get_window_extent(renderer) for t in [*labels, *ax.get_xticklabels(), *ax.get_yticklabels(), *keys]]
    for a, b in combinations(layout, 2):
        assert not a.overlaps(b), "Overlapping axis, lane or legend text"
    box = Bbox.union(layout)
    assert fig.bbox.contains(box.x0, box.y0) and fig.bbox.contains(box.x1, box.y1)
    for artist, start, end in interior:
        box = artist.get_window_extent(renderer)
        assert ax.transData.transform((start, 0))[0] <= box.x0 <= box.x1 <= ax.transData.transform((end, 0))[0]
    if target is None:
        target = OUTPUT / f"fig_schedule_n{n}_huber_cn.pdf"
    fig.savefig(target, facecolor="white", metadata={"CreationDate": None, "ModDate": None})
    plt.close(fig)
    result = dict(n=n, source=info["source"], source_sha256=sha(source), certificate=info["certificate"],
                certificate_sha256=sha(certificate), cmax=finish, equipment_end=release,
                secondary=info["secondary"], lanes=lanes, intervals=len(bars), events=len(data["events"]),
                chart=target.name, chart_sha256=sha(target))
    if full_width:
        result.update(figure_size_inches=[width, height], legend_rows=[[h.get_label() for h in row] for row in rows])
    return result


def main():
    os.environ["SOURCE_DATE_EPOCH"] = "0"
    plt.rcParams.update({"font.sans-serif": ["Microsoft YaHei", "SimHei", "DejaVu Sans"],
                         "axes.unicode_minus": False, "pdf.fonttype": 42})
    OUTPUT.mkdir(exist_ok=True)
    records = [draw(r) for r in read(ARCHIVE / "comparison.json") if r["summary"]["variant"] == "huber"]
    assert [r["n"] for r in records] == [4, 16, 75]
    (OUTPUT / "manifest.json").write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
