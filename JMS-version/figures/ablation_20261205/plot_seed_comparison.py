"""Render the 45 validated endpoints of the paired ablation comparison."""

import csv
import hashlib
import json
from pathlib import Path

import matplotlib as mpl
import matplotlib.pyplot as plt
import numpy as np
from matplotlib import font_manager, ticker
from matplotlib.lines import Line2D


HERE = Path(__file__).resolve().parent
DATA = HERE.parents[1] / "results/matched_c_rules_20261203/publication"
METHODS = ("full", "no_rerank", "no_spbs", "hem", "scip")
LABELS = ("RL-DMCT\n（完整）", "关闭重排", "移除 SPBS", "HEM", "SCIP 默认")
COLORS = {
    "B6": ("#6AAAC9", "#297FAA", "#17476D"),
    "D6": ("#E8AB65", "#C0712B", "#79411B"),
    "E6": ("#AE9BCD", "#8664B1", "#593C83"),
}
MARKERS = ("o", "s", "^")
SEEDS = (1, 2, 3)
INK, MUTED, GRID = "#202C35", "#34454F", "#DEE4E7"

# Bounds are expressed in the original units. Bars always start at zero.
# The separate gap panels resolve small differences between close objectives.
SCALES = {
    ("B6", "A"): (435, (0, 200, 400), (-0.30, 3.60), (0, 1, 2, 3)),
    ("B6", "B"): (89, (0, 40, 80), (32, 2900), (40, 200, 1000, 2500)),
    ("D6", "A"): (1850, (0, 800, 1600), (99.6, 108.2), (100, 104, 108)),
    ("D6", "B"): (5550, (0, 2500, 5000), (35000, 177000), (40000, 80000, 160000)),
    ("E6", "A"): (5650, (0, 2500, 5000), (108, 179), (110, 140, 170)),
    ("E6", "B"): (5550, (0, 2500, 5000), (95000, 159000), (100000, 125000, 150000)),
}


def read_endpoints():
    source = DATA / "by_seed.csv"
    certificate = json.loads((DATA / "validation.json").read_bytes())
    assert hashlib.sha256(source.read_bytes()).hexdigest() == certificate["artifacts_sha256"][source.name]
    with source.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    endpoints = {(r["case"], int(r["seed"]), r["method"]): r for r in rows}
    expected = {(case, seed, method) for case in COLORS for seed in SEEDS for method in METHODS}
    assert len(rows) == len(expected) and endpoints.keys() == expected
    return endpoints


def style_axes(ax):
    ax.set_xlim(-0.54, 4.54)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color=GRID, lw=0.55)
    ax.tick_params(axis="both", length=0, pad=3, colors=MUTED, labelsize=8.5)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#87959D")
    ax.spines["bottom"].set_linewidth(0.55)


def plot_objective(fig, endpoints, case, objective, left, top):
    width = 0.387
    bar = fig.add_axes([left, top - 0.095, width, 0.095])
    gap = fig.add_axes([left, top - 0.204, width, 0.083], sharex=bar)
    style_axes(bar)
    style_axes(gap)
    ymax, yticks, gap_bounds, gap_ticks = SCALES[case, objective]
    bar.set_ylim(0, ymax)
    bar.set_yticks(yticks)
    bar.yaxis.set_major_formatter(ticker.StrMethodFormatter("{x:,.0f}"))
    if objective == "B":
        gap.set_yscale("log")
        gap.yaxis.set_minor_locator(ticker.NullLocator())
    gap.set_ylim(*gap_bounds)
    gap.set_yticks(gap_ticks)
    gap.yaxis.set_major_formatter(ticker.StrMethodFormatter("{x:,.0f}"))
    bar.tick_params(axis="x", labelbottom=False)
    gap.set_xticks(range(len(METHODS)), LABELS)
    gap.tick_params(axis="x", pad=4)
    gap.get_xticklabels()[0].set_weight("bold")
    gap.get_xticklabels()[0].set_color(INK)
    unit = "s" if objective == "A" else "等效 s"
    bar.set_ylabel(f"目标值（{unit}）", fontsize=9, color=MUTED, labelpad=4)
    gap.set_ylabel("参照间隙（%）", fontsize=9, color=MUTED, labelpad=4)

    for seed, color, marker in zip(SEEDS, COLORS[case], MARKERS):
        records = [endpoints[case, seed, method] for method in METHODS]
        values = np.array([float(row["f_" + objective]) for row in records])
        gaps = np.array([float(row["gap_" + objective + "_ref_pct"]) for row in records])
        gaps[np.abs(gaps) < 1e-10] = 0
        assert np.all((values >= 0) & (values < ymax))
        assert np.all((gaps >= gap_bounds[0]) & (gaps < gap_bounds[1]))
        centers = np.arange(len(METHODS)) + (seed - 2) * 0.198
        bar.bar(centers, values, width=0.177, color=color, zorder=2)
        gap.plot(centers, gaps, color=color, linewidth=1.05, zorder=2)
        # Offsets and markers keep equal endpoints visible in monochrome, too.
        gap.scatter(centers, gaps, s=22, marker=marker, facecolor=color,
                    edgecolor="white", linewidth=0.55, zorder=3)


def main():
    for path in (Path("C:/Windows/Fonts/Deng.ttf"), Path("C:/Windows/Fonts/Dengb.ttf")):
        if path.exists():
            font_manager.fontManager.addfont(str(path))
    mpl.rcParams.update({
        "font.family": "sans-serif",
        "font.sans-serif": ["DengXian", "Noto Sans CJK SC", "Microsoft YaHei", "DejaVu Sans"],
        "mathtext.fontset": "stixsans", "pdf.fonttype": 42, "axes.unicode_minus": False,
    })
    endpoints = read_endpoints()
    fig = plt.figure(figsize=(8.95, 8.9), facecolor="white")
    for center, title in ((0.2815, r"工期  $f_A$"), (0.7755, r"工艺代价  $f_B$")):
        fig.text(center, 0.978, title, ha="center", va="center", fontsize=15,
                 fontweight="bold", color=INK)

    for index, case in enumerate(COLORS):
        header = 0.932 - index * 0.31
        fig.text(0.021, header, case, va="center", fontsize=13.5,
                 fontweight="bold", color=COLORS[case][-1])
        for n, (color, marker) in enumerate(zip(COLORS[case], MARKERS)):
            x = 0.105 + n * 0.079
            fig.add_artist(Line2D([x], [header], transform=fig.transFigure,
                                  marker=marker, markersize=5.7, linestyle="", color=color))
            fig.text(x + 0.011, header, f"种子 {n + 1}", va="center", fontsize=8.8, color=MUTED)
        fig.add_artist(Line2D([0.346, 0.965], [header, header], color=GRID, lw=0.8,
                              transform=fig.transFigure))
        for left, objective in ((0.089, "A"), (0.582, "B")):
            plot_objective(fig, endpoints, case, objective, left, header - 0.021)

    fig.text(0.02, 0.017, "同一实例、同一种子内比较五种配置。工艺代价的参照间隙采用对数刻度。",
             fontsize=8.8, color=MUTED)
    fig.savefig(HERE / "ablation_seed_comparison_cn.pdf", metadata={"Title": "配对时限下各配置的逐种子目标值与参照间隙"})
    fig.savefig(HERE / "ablation_seed_comparison_cn.png", dpi=220)
    plt.close(fig)


if __name__ == "__main__":
    main()
