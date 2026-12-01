"""Run one Table 4 comparator with the common SPBS start and paired cumulative budget."""
import argparse
from contextlib import contextmanager
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

from prepare import CASES, JMS, OUTPUT, digest, prepared_spec, store

HERE = Path(__file__).resolve().parent
sys.path.append(str(HERE.parent / "table4_equal_start_20261129"))
from worker import EPS, METHODS, read, save, save_pointer

GAPS = {"A": .0001, "B": .01}
PATIENCE = 120.
STALL_NODES = 100


class TimedEnd(Exception):
    """A phase boundary encountered while building a native model."""


def gap_met(upper, lower, target):
    return upper - lower <= EPS or (lower > 0 and (upper-lower) / lower <= target)


def better(method, stage, previous, current):
    a, b = (current[k] for k in ("cmax", "secondary"))
    old_a, old_b = (previous[k] for k in ("cmax", "secondary"))
    if method == "fb_only":
        return b < old_b - EPS
    if stage == "A":
        return a < old_a - EPS
    return a < old_a - EPS or (abs(a-old_a) <= EPS and b < old_b-EPS)


class Cell:
    def __init__(self, case, seed, method, output):
        self.method = method
        self.spec = prepared_spec(case, seed, output)
        target = output / "targets" / f"{case}__s{seed}.json"
        ref = read(target)
        self.cap = float(ref["T_R"])
        self.prep = self.spec["preparation_seconds"]
        if ref["input_sha256"] != self.spec["input_sha256"] or self.cap < self.prep-1e-6:
            raise ValueError("Incompatible reference budget or starting schedule")
        self.path = output / "cells" / f"{case}__{method}__s{seed}"
        self.path.mkdir(parents=True, exist_ok=True)
        self.identity = dict(case=case, seed=seed, method=method, source_sha256=self.spec["input_sha256"],
                             reference_sha256=digest(target), program_sha256=digest(Path(__file__)))
        self.clockfile = self.path / "clock.json"
        old_clock = read(self.clockfile) if self.clockfile.exists() else None
        if old_clock and old_clock["identity"] != self.identity:
            raise ValueError("The existing clock belongs to a different protocol")
        self.initial = read(JMS / self.spec["start_schedule"])
        met = self.spec["initial_certificate"]["metrics"]
        self.stage = {"fa_only":"A", "fb_only":"B", "lex_scip":"A", "nsga2":"NSGA"}[method]
        self.state = dict(stage=self.stage, stage_start=self.prep, improved_at=self.prep,
                          history=[], lb_A=self.spec["lb_A"], lb_B=self.spec["lb_B"])
        self.record = dict(metrics=met, stage=self.stage, stop_reason="certified_common_input")
        self.schedule, self.assignment = self.initial, None
        pointer = self.path / "latest.json"
        prior = float(old_clock["used_s"] if old_clock else self.prep)
        if pointer.exists():
            cp = read(pointer)
            self.record = cp["record"]
            if self.record["identity"] != self.identity:
                raise ValueError("Incompatible comparator checkpoint")
            prior = max(prior,cp["elapsed_s"])
            self.state = self.record["phase_state"]
            self.stage = self.state["stage"]
            if cp["data"]:
                self.schedule = read(self.path / cp["data"])
            if cp["assignment"]:
                self.assignment = read(self.path / cp["assignment"])
        self.progress = self.record["metrics"]
        self.began = time.monotonic()
        self.prior = prior
        self.reason = None
        self.prev_write = -100.
        self.phase_limit = self.cap
        self.live_record = {}

    def elapsed(self):
        return self.prior + time.monotonic()-self.began

    def deadline(self, cumulative):
        return self.began + cumulative - self.prior

    def window(self):
        return min(self.phase_limit, self.state["improved_at"] + PATIENCE, self.cap)

    def timed_reason(self):
        stop = self.window()
        if stop >= self.cap - .001:
            return "paired_wall_limit"
        if stop >= self.phase_limit - .001:
            return "registered_handoff_limit"
        return "no_verified_improvement_120s"

    def objective_met(self):
        a, b = (self.progress[k] for k in ("cmax", "secondary"))
        met_a = gap_met(a,self.state["lb_A"],GAPS["A"])
        met_b = gap_met(b,self.state["lb_B"],GAPS["B"])
        if self.stage == "NSGA":
            return met_a and met_b
        return met_a if self.stage == "A" else met_b

    def checkpoint(self):
        record = dict(self.record, identity=self.identity, phase_state=self.state)
        save_pointer(self.path, record, self.schedule, self.assignment, self.initial,
                     min(self.cap, self.elapsed()))
        self.prev_write = self.elapsed()

    def observe(self, record, schedule, assignment):
        now = self.elapsed()
        if now > self.window() or self.reason:
            return
        metrics = record["metrics"]
        advanced = better(self.method,self.stage,self.progress,metrics)
        if advanced:
            self.state["improved_at"] = now
        if self.stage != "NSGA" and record.get("global_lower") is not None:
            lb = "lb_" + self.stage
            self.state[lb] = max(self.state[lb],float(record["global_lower"]))
        self.record, self.schedule, self.assignment = record,schedule,assignment
        self.progress = metrics
        if advanced or now-self.prev_write >= 15:
            self.checkpoint()

    def stage_summary(self, reason):
        r = self.record
        return dict(stage=self.stage, stop=reason, elapsed_s=max(0,min(self.elapsed(),self.cap)-self.state["stage_start"]),
                    last_improved_s=self.state["improved_at"], f_A=self.progress["cmax"],f_B=self.progress["secondary"],
                    lb_A=self.state["lb_A"],lb_B=self.state["lb_B"], native_status=self.live_record.get("status",r.get("native_status")),
                    nodes=self.live_record.get("nodes",r.get("nodes")), evaluated=r.get("evaluated"), solver_s=self.live_record.get("solver_s"))

    def write_result(self):
        schedule_path = JMS/self.spec["start_schedule"]
        if self.schedule != self.initial:
            schedule_path=self.path/"endpoint.json.gz"
            save(schedule_path,self.schedule)
        result = dict(self.identity, f_A=self.progress["cmax"],f_B=self.progress["secondary"],
                      stop=self.state["history"][-1]["stop"],stage_history=self.state["history"],
                      limit_s=self.cap,charged_s=min(self.elapsed(),self.cap),actual_cumulative_wall_s=self.elapsed(),
                      common_preparation_s=self.prep,schedule=schedule_path.relative_to(JMS).as_posix(),
                      schedule_sha256=digest(schedule_path),native_validation=self.record.get("native_validation"),
                      start_f_A=self.spec["start_score"]["cmax"],start_f_B=self.spec["start_score"]["secondary"],
                      relative_gap_A=GAPS["A"],relative_gap_B=GAPS["B"],stall_nodes=STALL_NODES,
                      patience_s=PATIENCE,policy_calls=self.record.get("policy_calls"),evaluated=self.record.get("evaluated"))
        store(self.path/"result.json",result)

    @contextmanager
    def clock(self):
        stop = threading.Event()
        def tick():
            store(self.clockfile,dict(identity=self.identity,used_s=min(self.elapsed(),self.cap)))
        def loop():
            while not stop.wait(.75):
                tick()
        tick()
        thread=threading.Thread(target=loop,daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join()
            tick()


def native_phase(cell, local):
    import solver as lex
    from lex_control import _default_primary
    import single_objective
    start = lex._start

    def start_in_window(x, schedule, assignment, end):
        cut = min(end,cell.deadline(cell.window()))
        if time.monotonic() >= cut:
            raise TimedEnd
        try:
            return start(x,schedule,assignment,cut)
        except ValueError as exc:
            if "Cannot lift the starting events" in str(exc) and time.monotonic() >= cut-.1:
                raise TimedEnd from exc
            raise

    def optimize(x, observer, end):
        model=x.model
        model.setRealParam("limits/gap",GAPS[cell.stage])
        model.setLongintParam("limits/stallnodes",STALL_NODES)
        while True:
            left=min(end,cell.deadline(cell.window()))-time.monotonic()
            if left<=.002:
                cell.reason=cell.timed_reason()
                break
            model.setRealParam("limits/time",model.getSolvingTime()+left)
            model.optimize()
            if observer.error: raise observer.error
            status=str(model.getStatus())
            cell.live_record.update(status=status, nodes=model.getNTotalNodes(), solver_s=model.getSolvingTime())
            # A checked solution at or before the deadline is published by the native witness.
            if cell.elapsed() <= cell.window():
                observer.inspect()
            if status!="timelimit":
                break
        if str(model.getStatus())=="userinterrupt" and not observer.met_bound:
            raise KeyboardInterrupt

    with patch.object(lex,"_optimize",optimize),patch.object(lex,"_start",start_in_window):
        end=cell.deadline(cell.phase_limit)
        if cell.method in ("fa_only","fb_only"):
            return single_objective.run(cell.method,cell.schedule,cell.assignment,local,end,cell.observe)
        if cell.stage=="A":
            return _default_primary(cell.schedule,cell.assignment,local,end,cell.observe)
        return lex.solve_stage("B3",cell.schedule,cell.assignment,local,end,cell.observe)


def nsga_phase(cell, local):
    import target_methods as methods
    class JointGap(Exception):
        pass
    class Monitor(methods.Monitor):
        def possible(self,cmax,secondary=None):
            return False
        def remember(self, record, schedule, assignment):
            super().remember(record,schedule,assignment)
            if cell.objective_met():
                raise JointGap
    reference=dict(T_R=cell.cap,fA_R=cell.progress["cmax"])
    # The original engine accepts a single end time. Carry its population, front,
    # partial generation and RNG forward if an improvement extends the time window.
    while cell.elapsed() < cell.window()-.02:
        end=cell.deadline(cell.window())
        spec=dict(local,reference=reference,elapsed_seconds=min(cell.elapsed(),cell.cap))
        mon=Monitor("nsga2",spec,end,cell.observe)
        try:
            mon.registered_initial(cell.schedule)
            outcome=methods.nsga("nsga2",cell.schedule,cell.assignment,spec,mon)
            cell.observe(*outcome)
            if cell.objective_met():
                return "joint_analytic_gap"
        except JointGap:
            return "joint_analytic_gap"
        finally:
            mon.close()
    return cell.timed_reason()


def run(case,seed,method,output):
    output=output.resolve()
    from runner import controller_lock
    folder=output/"cells"/f"{case}__{method}__s{seed}"
    with controller_lock(folder/"worker.lock") as owner:
        if not owner or (folder/"result.json").exists():
            return
        cell=Cell(case,seed,method,output)
        with cell.clock():
            if cell.stage == "done":
                cell.write_result()
                return
            sys.path[:0]=[str(HERE.parent/"target_matched_20261127"),str(HERE.parent/"table4_comparators_20261127")]
            # Solver and policy imports are charged, exactly as for the reference workers.
            for stage in (("A","B") if method=="lex_scip" else (cell.stage,)):
                if stage!=cell.stage:
                    continue
                cell.reason=None
                cell.live_record={}
                cell.phase_limit=cell.cap
                if method=="lex_scip" and stage=="A":
                    n=int(case.split("_")[0][1:])
                    cell.phase_limit=min(cell.cap,{2:1200.,4:3600.,8:21600.,16:300.}[n])
                local=dict(cell.spec,lb_A=cell.state["lb_A"],lb_B=cell.state["lb_B"],
                           spbs_seconds=0.,memory_mib=10000,primary_cap=cell.progress["cmax"])
                certified=cell.objective_met()
                if certified:
                    reason="joint_analytic_gap" if stage=="NSGA" else "verified_input_gap"
                elif cell.elapsed()>=cell.window():
                    reason=cell.timed_reason()
                elif stage=="NSGA":
                    reason=nsga_phase(cell,local)
                else:
                    try:
                        outcome=native_phase(cell,local)
                        cell.observe(*outcome)
                        status=outcome[0]["stop_reason"]
                        if cell.reason or cell.elapsed()>=cell.window():
                            reason=cell.reason or cell.timed_reason()
                        elif cell.objective_met():
                            reason="objective_gap"
                        else:
                            reason={"stallnodelimit":"100_stalling_nodes","gaplimit":"native_gap"}.get(status,status)
                    except TimedEnd:
                        reason=cell.timed_reason()
                cell.state["history"].append(cell.stage_summary(reason))
                cell.stage="B" if method=="lex_scip" and stage=="A" and cell.elapsed()<cell.cap else "done"
                cell.state.update(stage=cell.stage,stage_start=min(cell.elapsed(),cell.cap),improved_at=min(cell.elapsed(),cell.cap))
                cell.checkpoint()
            cell.write_result()


if __name__=="__main__":
    parser=argparse.ArgumentParser(__doc__)
    parser.add_argument("case",choices=CASES)
    parser.add_argument("seed",type=int,choices=(1,2,3))
    parser.add_argument("method",choices=METHODS)
    parser.add_argument("--output",type=Path,default=OUTPUT)
    args=parser.parse_args()
    sys.path.insert(0,str(HERE.parent/"lex_campaign_20261127"))
    run(args.case,args.seed,args.method,args.output)
