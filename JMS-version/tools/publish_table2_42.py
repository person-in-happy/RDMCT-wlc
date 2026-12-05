"""Rebuild the 42-instance Table 2 from verified, content-addressed final schedules."""
import csv
import gzip
import hashlib
import json
import math
import sys
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from itertools import product
from pathlib import Path

JMS = Path(__file__).resolve().parents[1]
ROOT = JMS / "results"
OUT = ROOT / "table2_42_20261201"
LEVELS = (.1, .01, .0001)
OLD_LEVELS = dict(zip(("10pct", "1pct", "0p01pct"), LEVELS))
SIZES = (2, 4, 8, 16, 50, 75, 100)
MODES = ("4x1", "2x2", "mixed")
GRID = list(product(LEVELS, repeat=2))
TOL = 1e-4
sys.path.insert(0, str(JMS/"experiments/table2_large_20261201"))
from audit_large import audit_schedule


def read(path):
    return json.loads(path.read_bytes())


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


@lru_cache(maxsize=None)
def verify_endpoint(path, key):
    raw = (JMS/path).read_bytes()
    if path.endswith(".gz"):
        raw = gzip.decompress(raw)
    if digest(raw) != key:
        raise ValueError(f"Schedule checksum mismatch at {path}")
    sched = json.loads(raw)
    cfg = sched["config"]
    total = {r: sum(port[r] for port in cfg["load_ports"].values()) for r in MODES[:2]}
    recipe = "mixed" if min(total.values()) else max(total, key=total.get)
    audit = audit_schedule(sched, cfg)
    return sum(total.values()), cfg["cleaning_interval"], recipe, audit["f_A"], audit["f_B"], cfg


def old_rows(folder):
    for r in csv_rows(folder/"threshold_cells.csv"):
        n, h, recipe, *_ = verify_endpoint(r["schedule_path"], r["schedule_sha256"])
        if h != 10 or n == 2:
            continue
        yield dict(n=n, H=h, recipe=recipe, g_A=OLD_LEVELS[r["gA"]], g_B=OLD_LEVELS[r["gB"]],
                   f_A=r["f_A"], f_B=r["f_B"], handoff_f_A=r["A_upper"], primary_lower=r["A_lower"],
                   secondary_lower=r["B_lower"], actual_A_gap=r["A_gap"], actual_B_gap=r["B_gap"],
                   primary_status="gap_met", secondary_status="gap_met", seed=r["seed"],
                   handoff_sha256=r["primary_schedule_sha256"], schedule_path=r["schedule_path"],
                   schedule_sha256=r["schedule_sha256"], evidence=r["cell"])


def portfolio_rows(folder, h):
    for r in csv_rows(folder/"threshold_cells.csv"):
        case_path = folder/f"n{r['n']}_{r['recipe']}"
        schedule = case_path/"schedules"/(r["schedule_sha256"]+".json.gz")
        yield dict(r, H=h, schedule_path=schedule.relative_to(JMS).as_posix(),
                   evidence=(case_path/"grid.json").relative_to(JMS).as_posix())


def fmt(value):
    # Two decimal places for publication only. Selection always uses unrounded scores.
    v = Decimal(str(value)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    return format(v, "f").rstrip("0").rstrip(".") if v else "0"


def gap_tag(pair):
    return "(" + ", ".join(f"{x*100:g}%" for x in pair) + ")"


def main():
    campaigns = [("square_grid_20261125", 81), ("table2_large_20261201", 81),
                 ("table2_h3_large_20261201", 81), ("table2_h3_subset_20261201", 45),
                 ("table2_small_20261201", 90)]
    indexed, signatures, configs = {}, {}, {}
    for source, expected in campaigns:
        folder = ROOT/source
        path = folder/"threshold_cells.csv"
        filehash = digest(path.read_bytes())
        signatures[source] = filehash
        if source == "square_grid_20261125":
            assert read(folder/"validation.json")["grid_sha256"] == filehash
            incoming = list(old_rows(folder))
        elif source == "table2_small_20261201":
            status = read(folder/"status.json")
            assert status["completed"] == expected and not status["failed"]
            incoming = csv_rows(path)
        else:
            audit = read(folder/"validation.json")
            assert audit["csv_sha256"] == filehash and audit["cells"] == expected
            incoming = list(portfolio_rows(folder, 10 if source=="table2_large_20261201" else 3))
        assert len(incoming) == expected
        for r in incoming:
            n, h, mode, f_a, f_b, cfg = verify_endpoint(r["schedule_path"], r["schedule_sha256"])
            assert (n,h,mode) == (int(r["n"]),int(r["H"]),r["recipe"])
            # Check that the two H settings of each physical instance otherwise coincide.
            paired = {k:v for k,v in cfg.items() if k!="cleaning_interval"}
            assert configs.setdefault((n,mode), paired) == paired
            assert abs(f_a-float(r["f_A"]))<=TOL and abs(f_b-float(r["f_B"]))<=TOL
            key = (n,h,mode,float(r["g_A"]),float(r["g_B"]))
            assert key not in indexed
            numeric = {k:float(r[k]) for k in ("f_A","f_B","actual_A_gap","actual_B_gap",
                                               "handoff_f_A","primary_lower","secondary_lower")}
            assert all(math.isfinite(v) for v in numeric.values())
            assert (numeric["actual_A_gap"] <= key[3]+1e-7) == (r["primary_status"]=="gap_met")
            assert (numeric["actual_B_gap"] <= key[4]+1e-7) == (r["secondary_status"]=="gap_met")
            origin = r["evidence"]
            if source=="table2_small_20261201":
                record = JMS/origin
                assert record.with_suffix(".sha256").read_text().strip() == digest(record.read_bytes())
            indexed[key] = dict(**numeric, g_A=key[3], g_B=key[4], seed=int(r["seed"]),
                                primary_status=r["primary_status"], secondary_status=r["secondary_status"],
                                source=source, evidence=origin, handoff_sha256=r["handoff_sha256"],
                                schedule_path=r["schedule_path"],schedule_sha256=r["schedule_sha256"])
    assert set(indexed) == set(product(SIZES,(3,10),MODES,LEVELS,LEVELS))
    groups, lines, records = [], [], []
    for n,h,mode in product(SIZES,(3,10),MODES):
        batch = chr(ord("A")+SIZES.index(n))
        ident = batch+str((1 if h==3 else 4)+MODES.index(mode))
        settings = [indexed[n,h,mode,*pair] for pair in GRID]
        min_a = min(c["f_A"] for c in settings)
        min_b = min(c["f_B"] for c in settings if c["f_A"]<=min_a+TOL)
        best = [p for p,c in zip(GRID,settings) if c["f_A"]<=min_a+TOL and c["f_B"]<=min_b+TOL]
        widest = [p for p in best if not any(q!=p and q[0]>=p[0] and q[1]>=p[1] for q in best)]
        assert widest
        pair_strings = [f"({fmt(c['f_A'])}, {fmt(c['f_B'])})" for c in settings]
        best_tags = [gap_tag(p) for p in widest]
        marks = [indexed[n,h,mode,*p]["primary_status"] != "gap_met" or
                 indexed[n,h,mode,*p]["secondary_status"] != "gap_met" for p in widest]
        label = " / ".join(t+("†" if m else "") for t,m in zip(best_tags,marks))
        groups.append(dict(id=ident,n=n,H=h,recipe=mode,values=pair_strings,
                           best_label=label,best=widest, tied_best=best, best_min_A=min_a, best_conditional_B=min_b))
        for p,c in zip(GRID,settings):
            records.append(dict(id=ident,n=n,H=h,recipe=mode,**c,lex_best=p in best,selected=p in widest))
        texmode = {"4x1":r"$4\times1$","2x2":r"$2\times2$","mixed":"混合"}[mode]
        final = r"\,/\, ".join(tag.replace("%",r"\%")+(r"^{\dagger}" if m else "")
                               for tag,m in zip(best_tags, marks))
        lines.append(" & ".join([ident,str(n),str(h),texmode,
                     *["$"+p.replace(", ",",")+"$" for p in pair_strings],
                     "$"+final.replace(", ",",")+"$"])+r"\\")
        if ident.endswith("6") and n!=SIZES[-1]:
            lines.append(r"\midrule")
    OUT.mkdir(parents=True,exist_ok=True)
    table = JMS/"tables/table2_gap_rows.tex"
    table.parent.mkdir(exist_ok=True)
    table.write_text("\n".join(lines)+"\n",encoding="utf-8")
    payload = dict(tolerance=TOL, source_sha256=signatures, rows=groups, cells=records)
    (OUT/"table2.json").write_text(json.dumps(payload,ensure_ascii=False,allow_nan=False),encoding="utf-8")
    with (OUT/"threshold_cells.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        writer = csv.DictWriter(stream,fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    print("42 instances, 378 checks; chosen settings:", dict(Counter(r["best_label"] for r in groups)))
    print("A / B targets met:", *(sum(r[k]=="gap_met" for r in records)
                                      for k in ("primary_status","secondary_status")))
    for r in groups:
        print(r["id"],r["best_label"], fmt(r["best_min_A"]), fmt(r["best_conditional_B"]))


if __name__ == "__main__":
    main()
