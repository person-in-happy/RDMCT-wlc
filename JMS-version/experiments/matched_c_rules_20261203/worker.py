"""One front-first, seed-paired component trial with a single total time limit."""
import argparse
from contextlib import contextmanager
import json
import math
import msvcrt
import os
from pathlib import Path
import sys
import threading
import time

for setting in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[setting] = "1"
os.environ["CUDA_VISIBLE_DEVICES"] = ""

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "fixed_ablation_bde_20261201"))
from trial import audit_schedule, digest, read, save
import primary
import stages


@contextmanager
def exclusive(path):
    with path.open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        yield


class Progress:
    """Expose solver phases and preserve elapsed active time across process interruptions."""
    def __init__(self, folder, cap):
        self.folder = folder
        self.cap = cap
        self.phase = "preparing"
        self.offset = 0.
        self.started = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.pulse, daemon=True)

    def pulse(self):
        while not self.stop.is_set():
            used = self.offset
            if self.phase == "A":
                clock = self.folder / "primary/solver_clock.json"
                if clock.is_file():
                    used += read(clock)["used_s"]
            elif self.phase == "B" and self.started is not None:
                used += time.perf_counter() - self.started
            save(self.folder / "live.json", dict(phase=self.phase, charged_s=min(used, self.cap),
                                                 timestamp=time.time(), pid=os.getpid()))
            self.stop.wait(.5)


def run(args):
    folder = args.output.resolve()
    finite = math.isfinite(args.cap)
    if args.cap <= 0 or math.isnan(args.cap):
        raise ValueError("A positive time cap is required")
    key = dict(case=args.case, seed=args.seed, method=args.method, cap_s=args.cap if finite else None,
               source_sha256={name:digest(HERE / name) for name in ("worker.py","stages.py","primary.py")},
               gap_A=.01, gap_B=.01, secondary_scope="fixed handoff structure")
    if args.method != "full":
        reference = folder.parent / f"{args.case}__s{args.seed}__full" / "result.json"
        ref = read(reference)
        if not ref["valid"] or ref["method"] != "full" or (ref["case"], ref["seed"]) != (args.case, args.seed):
            raise ValueError("Mismatched full-method reference")
        if ref["source_sha256"] != key["source_sha256"] or abs(ref["charged_s"] - args.cap) > 1e-6:
            raise ValueError("Control time cap or frozen implementation differs from the reference")
        key["reference_sha256"] = digest(reference)
    spec = folder / "spec.json"
    if spec.exists() and read(spec) != key:
        raise ValueError("Input, measured reference, method or implementation changed since checkpoint")
    save(spec, key)
    if (folder / "result.json").exists():
        return

    previous = read(folder / "live.json") if (folder / "live.json").exists() else {}
    progress = Progress(folder, args.cap)
    progress.thread.start()
    try:
        cfg, lower = stages.case_config(args.case)
        initial, prep, evidence = stages.prepare(args.case, args.seed, args.method)
        if prep > args.cap:
            raise RuntimeError("Budget expires before the first verified preparation endpoint")
        assignment = stages.assignment(args.case, args.seed, args.method, initial, cfg)
        progress.offset, progress.phase = prep, "A"
        a = primary.run(folder / "primary", args.case, args.seed, args.method, cfg, initial, lower,
                        budget_s=args.cap-prep if finite else None, warm_values=assignment)
        if a["status"] not in ("gap_met", "time_limit"):
            raise RuntimeError(f"Primary stage did not reach an experimental endpoint: {a['status']} {a.get('error','')}")
        if digest(Path(a["schedule_path"])) != a["schedule_sha256"]:
            raise ValueError("Handoff checksum mismatch")
        schedule = read(Path(a["schedule_path"]))
        charged_a = prep + a["used_s"]
        b = dict(status="no_remaining_budget", charged_s=0., reached_gap=False)
        b_receipt = folder / "secondary.json"
        b_path = folder / "secondary_schedule.json.gz"
        if b_receipt.is_file():
            b = read(b_receipt)
            if b["handoff_sha256"] != a["schedule_sha256"] or b["schedule_sha256"] != digest(b_path):
                raise ValueError("Fixed-structure endpoint differs from its recorded handoff or checkpoint")
            schedule = read(b_path)
        elif a["status"] == "gap_met":
            ledger = folder / "secondary_spent.json"
            spent = read(ledger)["spent"] if ledger.exists() else 0.
            if previous.get("phase") == "B":
                spent = max(spent, previous["charged_s"] - charged_a)
            save(ledger, {"spent":spent})
            left = (args.cap - charged_a - spent) if finite else None
            if left is None or left > .001:
                progress.offset, progress.started, progress.phase = charged_a+spent, time.perf_counter(), "B"
                schedule, b = stages.secondary(schedule, seed=args.seed, remaining_s=left)
                if not b["in_budget"]:
                    schedule = read(Path(a["schedule_path"]))
                b["charged_s"] += spent
            else:
                b["charged_s"] = spent
            save(b_path, schedule)
            b.update(handoff_sha256=a["schedule_sha256"], schedule_sha256=digest(b_path))
            save(b_receipt, b)
        charged = charged_a + b["charged_s"]
        if finite and charged > args.cap + .001:
            raise RuntimeError(f"Charged time exceeds paired time limit: {charged} > {args.cap}")
        replay = audit_schedule(schedule, cfg)
        if not replay["valid"] or replay["physical_checks"] <= 0 or replay["f_A"] > a["f_A"]+1e-4:
            raise ValueError("Failed physical replay or makespan bound")
        if a["status"] == "time_limit" and not math.isclose(charged,args.cap,abs_tol=.05):
            raise ValueError("Primary time-limit result left an unexplained time balance")
        final_path = folder / "schedule.json.gz"
        save(final_path,schedule)
        result = dict(key, valid=True, charged_s=min(charged,args.cap), f_A=replay["f_A"], f_B=replay["f_B"],
                      preparation_s=prep, preparation=evidence, primary_status=a["status"], stage_A_s=a["used_s"],
                      primary_lower=a["lower"], actual_cut_calls=a.get("calls"), stage_B=b,
                      replay=replay, schedule_sha256=digest(final_path))
        save(folder / "result.json", result)
    finally:
        progress.stop.set()
        progress.thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, choices=("B6","D6","E6"))
    parser.add_argument("--seed", required=True, type=int, choices=(1,2,3))
    parser.add_argument("--method", required=True, choices=("full","no_rerank","no_spbs","hem","scip"))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cap", required=True, type=float)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with exclusive(args.output / "worker.lock"):
        run(args)
