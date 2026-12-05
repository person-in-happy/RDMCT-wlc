"""Physical endpoint, charged wall clock and shared preparation for one fixed-budget trial."""
import csv
import gzip
import hashlib
import json
import math
import msvcrt
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
BASE = JMS / "results/fixed_ablation_bde_20261201"
sys.path.insert(0, str(JMS / "tools"))
import verify_table2_large_rows as native
from audit_large import audit_schedule
from score import metrics

TOL = 1e-4
ARMS = ("full", "no_rerank", "no_spbs", "hem", "scip")
CASES = ("B3", "B6", "D6", "E6")


def read(path):
    data = path.read_bytes()
    if data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    return json.loads(data)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")
    if path.suffix == ".gz":
        data = gzip.compress(data, mtime=0)
    part = path.with_name(path.name + f".{os.getpid()}.tmp")
    part.write_bytes(data)
    for _ in range(20):
        try:
            os.replace(part, path)
            return
        except PermissionError:
            time.sleep(.04)
    os.replace(part, path)


def rel(path):
    return os.path.relpath(path.resolve(), JMS).replace("\\", "/")


def better(new, old):
    return (new[0] < old[0]-TOL or
            (abs(new[0]-old[0]) <= TOL and new[1] < old[1]-TOL))


class Trial:
    def __init__(self, base, case, seed, arm, stage_a, stage_b):
        self.base, self.case, self.seed, self.arm = base, case, seed, arm
        self.out = base / "cells" / f"{case}__s{seed}__{arm}"
        self.out.mkdir(parents=True, exist_ok=True)
        self.stage_a_s, self.stage_b_s, self.total_s = stage_a, stage_b, stage_a+stage_b
        with (JMS/"results/table2_42_20261201/threshold_cells.csv").open(encoding="utf-8-sig", newline="") as f:
            row, = [r for r in csv.DictReader(f) if r["id"] == case and r["selected"]=="True"]
        self.reference = row
        self.target = float(row["f_A"]), float(row["f_B"])
        self.lower = float(row["primary_lower"])
        self.cfg = native.Config(**read(JMS/row["schedule_path"])["config"])
        self.trace_file = self.out/"trace.json"
        self.trace = read(self.trace_file) if self.trace_file.is_file() else []
        self.best_path, self.best_values = None, (math.inf, math.inf)
        for r in self.trace:
            if better((r["f_A"],r["f_B"]), self.best_values):
                self.best_path = JMS/r["schedule_path"]
                self.best_values = (r["f_A"],r["f_B"])
        self.clock_file = self.out/"clock.json"
        old = read(self.clock_file) if self.clock_file.exists() else {}
        self.offset = old.get("used_s", 0.)
        pulse = self.out/"pulse.json"
        if old.get("active") and pulse.is_file():
            item = read(pulse)
            if item["session"] == old["session"]:
                self.offset = max(item["used_s"],self.offset)
        self.session = str(time.time_ns())
        self.started = None
        self.publish_clock()

    def elapsed(self):
        return self.offset + (0 if self.started is None else time.monotonic()-self.started)

    def budget_until(self, deadline):
        return max(0.,deadline-self.elapsed())

    def publish_clock(self):
        save(self.clock_file, dict(session=self.session, used_s=self.elapsed(), active=self.started is not None,
                                   stamp=time.time(), wall_budget=self.total_s))

    def start(self):
        if self.started is None:
            self.started = time.monotonic()
            self.publish_clock()

    def pause(self):
        self.offset = self.elapsed()
        self.started = None
        self.publish_clock()

    def prepare_shared(self, key, producer):
        """Freeze time while another paired worker prepares, then charge its actual preparation once."""
        self.pause()
        folder=self.base/"inputs"/self.case/f"s{self.seed}"
        folder.mkdir(parents=True,exist_ok=True)
        record=folder/(key+".json.gz")
        with (folder/(key+".lock")).open("a+b") as lock:
            while True:
                try:
                    lock.seek(0); msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1); break
                except OSError:
                    time.sleep(.5)
            if record.exists():
                item=read(record)
            else:
                begin=time.monotonic()
                result=producer()
                item=dict(payload=result, charged_s=time.monotonic()-begin)
                save(record,item)
        self.charge(key, item["charged_s"])
        self.start()
        return item["payload"],item["charged_s"]

    def charge(self,key,seconds):
        ledger=self.out/"preparation_charges.json"
        known=read(ledger) if ledger.exists() else {}
        if key not in known:
            self.offset += seconds
            known[key]=seconds
            save(ledger,known)
            self.publish_clock()

    def observe(self,schedule,stage,at=None,detail=None):
        when=self.elapsed() if at is None else at
        cutoff=self.total_s if stage.startswith("B:") else self.stage_a_s
        if when > cutoff + 1e-6:
            return False
        measurement=metrics(schedule)
        pair=(measurement["cmax"],measurement["secondary"])
        improves=better(pair,self.best_values)
        first_joint=(pair[0]<=self.target[0]+TOL and pair[1]<=self.target[1]+TOL and
                     not any(r["f_A"]<=self.target[0]+TOL and r["f_B"]<=self.target[1]+TOL for r in self.trace))
        if not improves and not first_joint:
            return False
        check=audit_schedule(schedule,self.cfg)
        if max(abs(check["f_A"]-pair[0]),abs(check["f_B"]-pair[1]))>2e-4:
            raise ValueError("Physical objective mismatch")
        path=self.out/"schedules"/f"{len(self.trace):04d}.json.gz"
        save(path,schedule)
        row=dict(at_s=when,stage=stage,f_A=pair[0],f_B=pair[1],schedule_path=rel(path),
                 schedule_sha256=digest(path),physical_checks=check["physical_checks"],detail=detail,
                 incumbent_accepted=improves)
        self.trace.append(row)
        save(self.trace_file,self.trace)
        if improves:
            self.best_path,self.best_values=path,pair
        return improves

    def initial_pdi(self):
        """Integral on the joint elapsed clock, using one certified global lower bound in every arm."""
        last=0.; area=0.; pct=100.
        for row in self.trace:
            if row["stage"].startswith("B:") or not row.get("incumbent_accepted",True):
                continue
            t=min(self.stage_a_s,max(last,row["at_s"]))
            area+=(t-last)*pct; last=t
            pct=100.*max(0.,row["f_A"]-self.lower)/max(abs(row["f_A"]),abs(self.lower))
        return area+(self.stage_a_s-last)*pct
