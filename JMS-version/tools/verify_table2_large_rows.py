"""Read-only verification of Table 2 handoff and endpoint schedules in the original model."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import gzip
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import statistics
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import psutil

JMS = Path(__file__).resolve().parents[1]
EXP = JMS / "experiments"
BASE = JMS / "results/table2_large_20261201"
OUT = JMS / "results/table2_large_rows_20261201"
for directory in ("table2_large_20261201", "pareto_rl_dmct_20261119", "scale75_repack_20261118",
                  "manuscript_cases_20261119", "square_residence_20261125"):
    sys.path.insert(0, str(EXP / directory))
from common import Config
from witness import sparse_witness
from audit_large import audit_schedule
import certificate
import solver as quadratic
import model
import joint_chamber_cycle_model
import joint_pairing_model
from scip_imports import scip


def packed(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def write(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, path)


def projection(x, values, physical):
    """Use the actual original generator's numeric inputs to check the original square block in SCIP."""
    m = scip.Model("square_objective_rows")
    m.hideOutput()
    assigned = {}

    def given(name, value):
        value = float(value)
        v = m.addVar(name=name, lb=value, ub=value)
        assigned[name] = value
        return v

    try:
        jobs = {}
        for key, job in x.jobs.items():
            if job["product"] is None:
                continue
            jobs[key] = dict(product=job["product"], load_e=float(job["load_e"]),
                             load_s=given(key+"_ch_load_s", job["load_s"]),
                             unload_s=given(key+"_ch_unload_s", job["unload_s"]))
        members = {key: given("pj_x_%s_%s_%s" % key, value) for key, value in x.pair.member.items()}
        clean = {(c,q,k): given(f"jc_kind_{c}_{q}_clean", v) if not isinstance(v,int) else v
                 for (c,q,k),v in x.cy.kind.items() if k == "clean"}
        counters = {key:given("jc_count_%s_%s" % key, v) for key,v in x.cy.counter.items()}
        part = SimpleNamespace(cfg=x.cfg, model=m, groups=x.groups, N=x.N, Q=x.Q, jobs=jobs,
                               pair=SimpleNamespace(member=members), cy=SimpleNamespace(kind=clean,counter=counters))
        obj, aux = quadratic.objective_terms(part, values, fixed=False)
        m.setObjective(obj, "minimize")
        tol = 1e-6
        m.setRealParam("numerics/feastol", tol)
        sol = m.createSol()
        try:
            inputs = assigned | aux
            for var in m.getVars(transformed=False):
                m.setSolVal(sol, var, inputs[var.name])
            if not m.checkSol(sol, completely=True, original=True, printreason=True):
                raise ValueError("Original quadratic-objective rows rejected the physical witness")
            result = float(m.getSolObjVal(sol))
            if abs(result - physical["f_B"]) > certificate.TOL:
                raise ValueError(f"Original quadratic objective {result} disagrees with replay {physical['f_B']}")
            return dict(valid=True, rows=m.getNConss(), fixed_physical_inputs=len(assigned),
                        auxiliary_variables=len(aux), f_B=result, native_scip_feastol=tol), aux
        finally:
            m.freeSol(sol)
    finally:
        m.freeProb()


class Stream(certificate.FullCheck):
    def __init__(self, values, physical):
        super().__init__(values)
        self.physical = physical

    def setObjective(self, objective, sense):
        # At this boundary the canonical backend has generated every row, and
        # the small set of physical inputs referenced by the objective is live.
        x = sys._getframe(1).f_locals["self"]
        if not isinstance(x, model.Integrated) or x.bounded:
            raise ValueError("Expected the complete original candidate space")
        self.candidates = dict(pairs=x.P, cycles_per_chamber=x.Q)
        self.square, self.aux = projection(x, self.values, self.physical)
        super().setObjective(objective, sense)


def check(data, cfg):
    if cfg.max_pairs or cfg.max_cycles:
        raise ValueError("The audit requires all original candidates")
    physical = audit_schedule(data, cfg)
    values = sparse_witness(cfg, data)
    stream = Stream(values, physical)
    api = SimpleNamespace(Model=lambda _:stream, quicksum=sum)
    with ExitStack() as patches:
        for module in (model, joint_pairing_model, joint_chamber_cycle_model):
            patches.enter_context(patch.object(module, "scip", api))
        try:
            model.Integrated(cfg)
        except certificate.RowsDone:
            pass
        else:
            raise ValueError("The original generator did not reach its objective")
    replay = dict(rows=stream.rows, variables=sum(stream.types.values()), types=dict(stream.types),
                  absolute_row_tolerance=certificate.TOL, integral_tolerance=1e-5,
                  candidates=stream.candidates, f_A=physical["f_A"])
    assignment = stream.nonzero | {name: value for name,value in stream.aux.items() if value}
    return dict(physical=physical, original_linear=replay, original_quadratic=stream.square), assignment


def sources():
    import common, witness, audit_large, score, pjobs, pjob_order, grippers, validate, physical_validate, finite_budget
    files = [Path(__file__)] + [Path(m.__file__) for m in (model,joint_chamber_cycle_model,joint_pairing_model,
        certificate,quadratic,common,witness,audit_large,score,pjobs,pjob_order,grippers,validate,physical_validate,finite_budget)]
    return {p.resolve().relative_to(JMS.parent).as_posix():digest(p.read_bytes()) for p in files}


def inventory(base):
    rows, work = [], {}
    completed = 0
    for n,recipe in read(base/"protocol.json")["cases"]:
        folder = base / f"n{n}_{recipe}"
        if not (folder/"done.json").exists():
            continue
        gridfile = folder/"grid.json"
        if digest(gridfile.read_bytes()) != read(folder/"done.json")["grid_sha256"]:
            raise ValueError(f"Grid checksum changed at {folder}")
        grid = read(gridfile)
        if len(grid) != 9 or len({(r["g_A"],r["g_B"]) for r in grid}) != 9:
            raise ValueError(f"Threshold grid incomplete at {folder}")
        completed += 1
        for r in grid:
            rows.append(dict(case=folder.name, g_A=r["g_A"], g_B=r["g_B"],
                             handoff_sha256=r["handoff_sha256"], schedule_sha256=r["schedule_sha256"]))
            for role in ("handoff","schedule"):
                key = r[role+"_sha256"]
                work[key] = (folder, n, recipe)
    return completed, rows, work


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=BASE)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--follow", action="store_true", help="Wait for every case in the frozen protocol")
    parser.add_argument("--limit", type=int, help="Stop after this many new endpoint receipts for a recovery test")
    args = parser.parse_args()
    base, out = args.base.resolve(), args.out.resolve()
    if out == base or out.is_relative_to(base):
        raise ValueError("Write audit artifacts outside the production directory")
    out.mkdir(parents=True, exist_ok=True)
    lock = (out/"audit.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        print("The existing audit is active.",flush=True)
        return
    manifest = sources()
    contract = digest(packed([manifest,digest((base/"protocol.json").read_bytes())]))
    write(out/"sources.json", packed(manifest))
    start = time.monotonic()
    expected = len(read(base/"protocol.json")["cases"])
    count = 0
    last_status = None
    cache = {}
    while True:
        cases, rows, work = inventory(base)
        receipts = {}
        for key in work:
            path = out/"receipts"/(key+".json")
            if path.exists():
                rec = cache.get(key)
                if not rec:
                    rec = read(path)
                    assign = out/"assignments"/(key+".json.gz")
                    if rec["contract"] != contract or rec["assignment_sha256"] != digest(assign.read_bytes()):
                        raise ValueError(f"Audit receipt changed or was produced with different sources: {key}")
                    cache[key] = rec
                receipts[key] = rec
        todo = [key for key in work if key not in receipts]
        ratios = [v["elapsed_s"]/(v["n"]/50)**2 for v in receipts.values()]
        coefficient = statistics.median(ratios) if ratios else 14.1
        eta = sum(coefficient*(work[key][1]/50)**2 for key in todo)
        elapsed = time.monotonic() - start
        active = work[todo[0]][0].name if todo else None
        status = dict(cases_published=cases,expected_cases=expected,endpoints_identified=len(work),
                      endpoints_verified=len(receipts),failures=0, next_case=active,elapsed_s=elapsed,
                      estimated_total_known_s=elapsed+eta,estimated_remaining_known_s=eta,
                      eta_basis="One concurrent audit. Size-squared extrapolation from completed receipts or 14.1 s at 50 mixed wafers. Pending unpublished cases excluded.")
        write(out/"status.json", packed(status))
        line = (cases,len(receipts),len(work),active)
        if line != last_status:
            print(f"{len(receipts)}/{len(work)} endpoints verified | published cases {cases}/{expected} | "
                  f"elapsed {elapsed:.0f}s | ETA {eta:.0f}s for known endpoints | next {active}", flush=True)
            last_status = line
        if not todo:
            if cases == expected or not args.follow:
                write(out/"coverage.json", packed(dict(contract=contract,complete=cases==expected,
                     grid_cells=rows, unique_endpoints=list(receipts), verified_cases=cases, expected_cases=expected,
                     original_linear_rows=sum(v["original_linear"]["rows"] for v in receipts.values()),
                     original_quadratic_rows=sum(v["original_quadratic"]["rows"] for v in receipts.values()),
                     wall_s=elapsed)))
                return
            time.sleep(3)
            continue
        key = todo[0]
        folder, n, recipe = work[key]
        if psutil.virtual_memory().available < (5 if n>=100 else 3)*1024**3:
            time.sleep(5)
            continue
        begin = time.monotonic()
        source = folder/"schedules"/(key+".json.gz")
        raw = gzip.decompress(source.read_bytes())
        if digest(raw) != key:
            raise ValueError(f"Physical schedule hash mismatch at {source}")
        result, assignment = check(json.loads(raw), Config(**read(folder/"config.json")))
        encoded = gzip.compress(packed(dict(default=0,nonzero=assignment)),compresslevel=3,mtime=0)
        dest = out/"assignments"/(key+".json.gz")
        write(dest, encoded)
        peak = getattr(psutil.Process().memory_info(),"peak_wset",None)
        result.update(valid=True,contract=contract,schedule_sha256=key,assignment_sha256=digest(encoded),
                      n=n,recipe=recipe,elapsed_s=time.monotonic()-begin,process_peak_rss_bytes=peak,
                      created_utc=datetime.now(timezone.utc).isoformat())
        write(out/"receipts"/(key+".json"),packed(result))
        count += 1
        if args.limit and count >= args.limit:
            print("Stopped at a committed receipt for the requested recovery test.",flush=True)
            return


if __name__ == "__main__":
    main()
