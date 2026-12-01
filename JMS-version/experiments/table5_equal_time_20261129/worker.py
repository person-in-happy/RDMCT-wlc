"""Extend the three published seed-3 endpoints on their remaining charged wall time."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
SQUARE = HERE.parent / "square_residence_20261125"
DATA = JMS / "results/square_residence_20261125/table5/table5_seeds.csv"
OUT = JMS / "results" / HERE.name
ARMS = ("no_rerank", "no_spbs", "hem")
os.environ.update({k: "1" for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS")})
sys.path.insert(0, str(SQUARE))
import paired_rerun as legacy
from score import metrics
from solver import objective_terms

original = legacy.paired.original
original.solve = legacy.paired.Method()
legacy.paired.metrics = metrics
legacy.paired.objective_terms = objective_terms
solve = original.solve
EPS = original.TOL


def read(p):
    return json.loads(p.read_text("utf-8-sig"))


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def rows():
    with DATA.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def select(seed, arm):
    return next(r for r in rows() if int(r["seed"]) == seed and r["arm"] == arm)


def check_archive(row):
    directory = JMS / row["source"]
    for name, key in (("schedule.json", "schedule_sha256"), ("assignment.json.gz", "assignment_sha256")):
        assert digest(directory / name) == row[key]
    certificate = next(p for p in directory.glob("*.json") if digest(p) == row["certificate_sha256"])
    proof = read(certificate)
    assert proof["replay"]["valid"] and int(row["rows"]) == 71940
    f = metrics(read(directory / "schedule.json"))
    for k, col in (("cmax", "f_A"), ("secondary", "f_B")):
        assert abs(f[k] - float(row[col])) < EPS
    return directory


class ExtendedTrial(original.Trial):
    phase_b = legacy.paired.ResidenceTrial.phase_b

    def __init__(self, arm, dest, extra_limit=None):
        self.seed, self.arm, self.dest = 3, arm, dest
        self.dest.mkdir(parents=True, exist_ok=True)
        row, ref = select(3, arm), select(3, "full")
        archived = check_archive(row)
        self.limit = float(ref["used_s"])
        self.old_used = float(row["used_s"])
        if extra_limit is not None:
            self.limit = min(self.limit, self.old_used + extra_limit)
        self.src, self.initial, self.data = solve.source(self.seed, arm)
        self.cfg = solve.Config(**self.data["config"])
        protocol = solve.read(original.old.OUT / "protocol.json")
        assert self.initial["assignment_sha256"] == protocol["inputs"][f"3/{'no_spbs' if arm == 'no_spbs' else 'full'}"]
        self.checkpoints = protocol["checkpoints"]
        lower = original.old.common_bound(self.cfg)
        self.key = dict(seed=3, arm=arm, prior_schedule=row["schedule_sha256"], prior_assignment=row["assignment_sha256"],
                        ref_schedule=ref["schedule_sha256"], weights=self.checkpoints, limit=self.limit,
                        old_used=self.old_used, program=digest(Path(__file__)), protocol="restart_A_zero_gap_B_on_shorter")
        self.clock = None
        self.last = 0.
        progress = dest / "progress.json"
        if progress.exists():
            self.s = solve.read(progress)
            assert self.s["key"] == self.key
            self.offset = self.s["charged_s"]
            pulse = dest / "clock.json"
            if pulse.exists() and read(pulse)["attempt"] == self.s["attempt"]:
                self.offset = max(self.offset, min(self.limit, read(pulse)["charged_s"]))
            lease = dest / "active_clock.json"
            if lease.exists():
                record = read(lease)
                if record["attempt"] == self.s["attempt"] and record.get("active"):
                    import psutil
                    try:
                        worker = psutil.Process(record["pid"])
                        if worker.create_time() == record["created"] and worker.is_running():
                            raise RuntimeError("Previous worker still owns this trial")
                    except psutil.NoSuchProcess:
                        pass
            self.s["attempt"] += 1
        else:
            self.offset = self.old_used
            self.s = dict(key=self.key, stage="A", calls=int(row["cut_rounds"]), attempt=1, hit=False,
                          lower=lower, handoff=None, last_secondary_a=float(row["f_A"]),
                          best=dict(a=float(row["f_A"]), b=float(row["f_B"]), at=self.offset,
                                    path=str(archived/"assignment.json.gz"), cycles=None, digest=row["assignment_sha256"]))
        self.persist()

    def start(self):
        super().start()
        import psutil
        proc = psutil.Process()
        solve.save(self.dest/"active_clock.json",dict(active=True,attempt=self.s["attempt"],pid=proc.pid,created=proc.create_time()))

    def freeze(self):
        super().freeze()
        solve.save(self.dest/"active_clock.json",dict(active=False,attempt=self.s["attempt"]))

    def meets(self, a, b):
        return False

    def observe(self, x, sol, at):
        super().observe(x, sol, at)
        if self.s["stage"] == "A" and self.s["best"]["a"] < self.s["last_secondary_a"]-EPS:
            x.model.interruptSolve()

    def phase_a(self):
        configure = solve.cell.scip_settings
        def zero_gap(model, task, folder):
            return configure(model, dict(task, gap=0.), folder)
        with patch.object(solve.cell, "scip_settings", zero_gap):
            super().phase_a()
        if self.s["best"]["a"] < self.s["last_secondary_a"]-EPS:
            self.s.update(stage="B", handoff=dict(self.s["best"]))
        else:
            self.s["stage"]="A"
        self.persist()

    def run_extension(self):
        stop = "paired_budget"
        while self.elapsed() < self.limit-1e-6:
            if self.s["stage"] == "A":
                self.phase_a()
                if self.s["stage"] == "A" and self.elapsed()<self.limit-1e-6:
                    if self.s["best"]["a"]-self.s["lower"] > EPS:
                        raise RuntimeError("Primary search returned early with an unresolved bound")
                    stop="search_exhausted"
                    break
            if self.s["stage"] == "B" and self.elapsed() < self.limit-1e-6:
                self.phase_b()
                if self.elapsed() >= self.limit-1e-6:break
                if not self.s.get("exhausted"):
                    raise RuntimeError("Unexpected stage-B stop before budget")
                self.s.update(stage="A", last_secondary_a=self.s["best"]["a"], exhausted=False)
                if self.s["best"]["a"]-self.s["lower"] <= EPS:
                    stop="search_exhausted"
                    break
                self.s["attempt"] += 1
                self.persist()
        checked=self.replay(self.s["best"])
        f=metrics(checked[0])
        assert self.s["best"]["at"] <= self.limit and checked[3]["valid"] and checked[4]==71940
        solve.store_primary(self.dest/"endpoint",checked,dict(reason=stop))
        solve.save(self.dest/"result.json",dict(key=self.key, seed=3,arm=self.arm,f_A=f["cmax"],f_B=f["secondary"],
            used_s=self.s["charged_s"],budget_s=self.limit,old_s=self.old_used,extra_s=self.s["charged_s"]-self.old_used,
            calls=self.s["calls"],stop=stop,lower=self.s["lower"],witness_s=self.s["best"]["at"],rows=checked[4],
            schedule_sha256=digest(self.dest/"endpoint/schedule.json"),assignment_sha256=digest(self.dest/"endpoint/assignment.json.gz")))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("arm",choices=ARMS)
    parser.add_argument("--dest",type=Path)
    parser.add_argument("--test-seconds",type=float)
    args=parser.parse_args()
    if args.test_seconds is not None and args.dest is None:parser.error("A test requires an isolated directory")
    path=args.dest or OUT/("s3_"+args.arm)
    path.mkdir(parents=True,exist_ok=True)
    import msvcrt
    with (path/"worker.lock").open("a+b") as lock:
        lock.seek(0)
        try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError: sys.exit(0)
        if not (path/"result.json").exists():
            ExtendedTrial(args.arm,path,args.test_seconds).run_extension()
