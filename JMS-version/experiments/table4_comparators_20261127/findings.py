"""Write the paired comparison for the manuscript after all native audits pass."""
import csv
import json
from pathlib import Path

from publish import write

JMS = Path(__file__).resolve().parents[2]
OUT = JMS / "results/table4_comparators_20261127"
PAPER = JMS / "revisions/20261127_table4_comparators"


def findings(out=OUT, paper=PAPER):
    data = json.loads((out / "publication.json").read_bytes())
    native = json.loads((out / "native_audit.json").read_bytes())
    if not (data["complete"] and native["complete"] and data["audited_runs"] == native["verified"] == 75):
        raise ValueError("The paired summary requires all 75 independent audits")
    counts = data["paired_counts"]
    with (out / "paired_lexicographic.csv").open(encoding="utf-8-sig", newline="") as src:
        pairs = list(csv.DictReader(src))
    def tally(method):
        c = counts[method]
        if c["matched_seeds"] != 15:
            raise ValueError("Incomplete matched comparison")
        return f"{c['win']}胜、{c['tie']}平、{c['loss']}负"
    lines = [r"\paragraph{固定预算下的配对结果}",
             f"表~\\ref{{tab:matched-objectives-cn}}B的五个配置产生15组同种子比较。按生产目标的字典序，"
             f"RL-DMCT对仅优化$f_A$为{tally('fa_only')}，对仅优化$f_B$为{tally('fb_only')}。"]
    tied = [r for r in pairs if r["comparator"] == "fa_only"
            and r["deciding_objective"] in ("both", "f_B")]
    improved = sum(r["outcome"] == "win" for r in tied)
    if tied:
        lines.append(f"与仅优化$f_A$取得相同工期的{len(tied)}组中，RL-DMCT在{improved}组进一步降低了工艺目标。")
    else:
        lines.append("与仅优化$f_A$的15组比较均由总加工时间决定。")
    lines.append(f"RL-DMCT与NSGA-II选出的排程相比为{tally('nsga2')}，与顺序SCIP相比为{tally('lex_scip')}。")
    with (out / "nsga_front.csv").open(encoding="utf-8-sig", newline="") as src:
        front = list(csv.DictReader(src))
    dominated = 0
    for row in (r for r in pairs if r["comparator"] == "nsga2"):
        c, b = float(row["rl_f_A"]), float(row["rl_f_B"])
        choices = [(float(p["f_A"]), float(p["f_B"])) for p in front
                   if (p["case"], p["seed"]) == (row["case"], row["seed"])]
        if not choices:
            raise ValueError("Missing matched NSGA-II empirical front")
        ec, eb = data["primary_tolerance"], data["secondary_tolerance"]
        dominated += any(x <= c + ec and y <= b + eb and (x < c - ec or y < b - eb) for x, y in choices)
    lines.append(f"考察NSGA-II各次搜索保留的全部非支配排程，有{dominated}组包含支配同组RL-DMCT排程的解。")
    means = {(r["case"], r["method"]): r for r in data["moments"]}
    small = [means["n4_h3", m]["mean_f_A"] for m in ("rl_lex", "nsga2")]
    large = [means["n16_h10", m]["mean_f_A"] for m in ("rl_lex", "nsga2")]
    lines.append(f"4片、$H=3$时，RL-DMCT和NSGA-II的平均总加工时间分别为{small[0]:.2f}和{small[1]:.2f}~s。"
                 f"在16片、$H=10$时，对应均值为{large[0]:.2f}和{large[1]:.2f}~s。")
    rl8, ns8 = (means["n8_h3", m] for m in ("rl_lex", "nsga2"))
    if ns8["mean_f_A"] < rl8["mean_f_A"] and ns8["mean_f_B"] > rl8["mean_f_B"]:
        lines.append(f"8片时，NSGA-II将平均工期由RL-DMCT的{rl8['mean_f_A']:.0f}~s缩短至{ns8['mean_f_A']:.2f}~s，"
                     f"相应工艺分均值由{rl8['mean_f_B']:.2f}升至{ns8['mean_f_B']:.2f}等效秒。")
    with (out / "by_seed.csv").open(encoding="utf-8-sig", newline="") as src:
        all_runs = list(csv.DictReader(src))
    big_rl = [r for r in all_runs if r["n"] == "16" and r["method"] == "rl_lex"]
    same_as_start = 0
    for r in big_rl:
        start = json.loads((out/"cells"/f"{r['case']}__rl_lex__s{r['seed']}"/"spec.json").read_bytes())["start_score"]
        same_as_start += (abs(float(r["f_A"])-start["cmax"]) <= data["primary_tolerance"]
                          and abs(float(r["f_B"])-start["secondary"]) <= data["secondary_tolerance"])
    if same_as_start:
        lines.append(f"RL-DMCT在两档16片配置共运行6次，其中{same_as_start}次返回的两项目标值与共同初解相同。")
    process_only = [r for r in all_runs if r["method"] == "fb_only"]
    at_horizon = 0
    for r in process_only:
        spec = json.loads((out/"cells"/f"{r['case']}__fb_only__s{r['seed']}"/"spec.json").read_bytes())
        at_horizon += abs(float(r["f_A"])-spec["config"]["horizon"]) <= data["primary_tolerance"]
    if at_horizon:
        lines.append(f"仅优化$f_B$时，有{at_horizon}次运行返回的排程在模型时间上限完成回片，其工期计入对应均值。")
    dest = paper / "table4_findings.tex"
    write(dest, ("\n".join(lines) + "\n").encode("utf8"))
    return dest


if __name__ == "__main__":
    print(findings())
