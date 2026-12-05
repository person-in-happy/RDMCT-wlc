"""Compare single-objective schedules and paired post-handoff searches on Table 2 inputs."""
import argparse
import csv
from dataclasses import replace
import gzip
import io
import json
import msvcrt
from pathlib import Path
import statistics
import subprocess
import sys
import time
from unittest.mock import patch

import psutil
import single

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results/table4_objectives_20261201"
GRID = JMS / "results/table2_42_20261201/threshold_cells.csv"
OLD = JMS / "results/square_table4_20261125/publication.json"
CASES = ("A3", "B3", "B6", "C3", "C6", "D3", "D6")
STAGES = {"SCIP": (("full", 18.),), "RL-DMCT": (("fixed", 6.), ("orders", 6.), ("full", 6.))}
EPS = 2e-4
sys.path.insert(0, str(JMS / "tools"))
import verify_table2_large_rows as v
from score import metrics, physical_lower
from bounds import capacity


def read(p):
    raw = p.read_bytes()
    return json.loads(gzip.decompress(raw) if p.suffix == ".gz" else raw)


def save(p, value):
    raw = v.packed(value)
    v.write(p, gzip.compress(raw, mtime=0) if p.suffix == ".gz" else raw)


def sha(path):
    return v.digest(path.read_bytes())


def rel(path):
    return path.relative_to(JMS).as_posix()


def checked(ok, message):
    if not ok:
        raise ValueError(message)


def table2_rows():
    with GRID.open(encoding="utf-8-sig", newline="") as f:
        return {r["id"]: r for r in csv.DictReader(f) if r["selected"] == "True"}


def audit(data, values):
    with patch.object(v, "sparse_witness", lambda cfg, schedule: values):
        proof, _ = v.check(data, v.Config(**data["config"]))
    return proof


def receipt(folder, data, values, proof, details):
    sched, assignment = folder / "schedule.json.gz", folder / "assignment.json.gz"
    save(sched, data)
    save(assignment, {"default": 0, "nonzero": {k: x for k, x in values.items() if x}})
    rec = dict(details, replay=proof, metrics=metrics(data), schedule=rel(sched),
               schedule_sha256=sha(sched), assignment=rel(assignment), assignment_sha256=sha(assignment))
    save(folder / "result.json", rec)
    return rec


def restore(folder):
    r = read(folder / "result.json")
    for key in ("schedule", "assignment"):
        checked(sha(JMS / r[key]) == r[key+"_sha256"], "Changed " + r[key])
    return r


def inputs(case, row):
    n, h = int(row["n"]), int(row["H"])
    rec = next(r for r in read(OLD)["records"] if (r["arm"], r["seed"], r["n"], r["H"]) == ("A", 1, n, h))
    a = (JMS / rec["schedule_path"]).parent
    b = (JMS / f"results/huber_residence_20261125/runs/t4_1_{n}_{h}_1_free/B" if n < 16
         else JMS / f"results/table4_extended16_20261125/H{h}/free")
    return {"A": (a, a / "primary.json"), "B": (b, b / "result.json")}, rec


def anchors(case, row, folder):
    table_schedule = JMS / row["schedule_path"]
    raw = table_schedule.read_bytes()
    checked(row["schedule_sha256"] in (v.digest(raw), v.digest(gzip.decompress(raw)) if table_schedule.suffix == ".gz" else ""), "Table 2 schedule hash")
    target = read(table_schedule)
    tm = metrics(target)
    checked(all(abs(tm[key]-float(row[field])) < EPS for key,field in (("cmax","f_A"),("secondary","f_B"))), "Table 2 score")
    locations, primary = inputs(case, row)
    anchors_ = {}
    for arm, (src, evidence) in locations.items():
        dest = folder / arm
        if (dest / "result.json").exists():
            anchors_[arm] = restore(dest)
            continue
        data = read(src / "schedule.json")
        proof = read(evidence)
        hashes = proof.get("files", proof)
        for name, field in (("schedule.json","schedule_sha256"),("assignment.json.gz","assignment_sha256")):
            checked(sha(src/name) == hashes.get(name,hashes.get(field)), "Archive checksum mismatch")
        if arm == "A":
            checked(sha(evidence) == primary["certificate_sha256"] or
                    sha(src/"schedule.json") == primary["schedule_sha256"], "Different primary endpoint")
        else:
            checked(proof.get("mode") == "free" or "unrestricted product makespan" in proof.get("scope",""),
                    "Secondary endpoint must be the original uncapped solve or construction")
        diffs = {k: [data["config"].get(k), target["config"].get(k)] for k in set(data["config"]) | set(target["config"])
                 if data["config"].get(k) != target["config"].get(k)}
        checked(not diffs or diffs == {"horizon":[100000,10000]}, f"Physical configuration differs: {diffs}")
        data = dict(data, config=target["config"])
        values = v.quadratic.cell.values(src / "assignment.json.gz")
        template_replay = audit(data, values)
        opt = metrics(data)
        if arm == "A":
            lower = max(float(row["primary_lower"]), primary["lower"])
            checked(lower-EPS <= opt["cmax"] <= (1+float(row["g_A"]))*lower+EPS, "Pure A handoff misses Table 2 gap")
        else:
            lower = physical_lower(v.Config(**target["config"]))
            checked(abs(lower-opt["secondary"]) < 1e-6, "The unrestricted physical lower bound is not attained")
        data, values, proof_target, scalar = single.solve(sys.modules[__name__],data,values,arm,lower,dest)
        if arm=="A":
            checked(metrics(data)["cmax"]<=(1+float(row["g_A"]))*lower+EPS,"Fresh primary misses Table 2 tolerance")
        details = dict(id=case, arm=arm, source=rel(src), source_proof=rel(evidence), source_proof_sha256=sha(evidence),
                       source_schedule_sha256=sha(src/"schedule.json"), source_assignment_sha256=sha(src/"assignment.json.gz"),
                       bound=lower, configuration_changes=diffs, seed=1, template_replay=template_replay, scalar_solve=scalar,
                       bound_evidence=[row["evidence"], primary["gate"]] if arm=="A" else ["experiments/square_residence_20261125/score.py"],
                       selection="fresh scalar solve, no prior continuous times or tie-break",
                       objective="f_A" if arm=="A" else "f_B", objective_scope="fixed template; certified unrestricted lower bound")
        anchors_[arm] = receipt(dest, data, values, proof_target, details)
    return anchors_, dict(metrics=tm, g_A=float(row["g_A"]), g_B=float(row["g_B"]), schedule=row["schedule_path"],
                          schedule_sha256=row["schedule_sha256"], evidence=row["evidence"], evidence_sha256=sha(JMS/row["evidence"]))


def optimize(folder, parent, domain, allowance, target, handoff):
    data = read(JMS / parent["schedule"])
    values = v.quadratic.cell.values(JMS / parent["assignment"])
    cfg = v.Config(**data["config"])
    cap = handoff["metrics"]["cmax"]
    lower = physical_lower(cfg)
    before = metrics(data)
    folder.mkdir(exist_ok=True, parents=True)
    base = dict(domain=domain, allocated_solver_seconds=allowance, cap=cap, g_B=target, input_sha256=parent["schedule_sha256"])
    clockfile = folder/"clock.json"
    spent = read(clockfile)["used"] if clockfile.exists() else 0.
    if before["secondary"] <= lower*(1+target)+1e-8 or allowance-spent < .03:
        result = dict(parent, stage=dict(base, status="global_gap_met" if before["secondary"]<=lower*(1+target)+1e-8 else "time_exhausted_on_resume",
                                          lower=lower, charged_solver_s=spent, nodes=0))
        save(folder/"result.json",result)
        return result
    plan = capacity(cfg, cap + 2e-6)
    x = v.model.Integrated(replace(cfg, max_pairs=plan["pairs"], max_cycles=plan["cycles"]))
    m = x.model
    try:
        v.quadratic.cell.scip_settings(m,dict(n=x.N,seed=1,seconds=allowance-spent,gap=target),folder)
        # Tiny native postsolve residuals must not change the paired handoff/cap.
        # This tolerance stays below the 2e-4 full physical row replay threshold.
        m.setRealParam("numerics/feastol",1e-5)
        variables = list(m.getVars(transformed=False))
        m.addCons(x.cmax <= cap + 1e-7)
        if domain != "full":
            for var in variables:
                if var.vtype()=="CONTINUOUS" or var.name.startswith("sync_"):
                    continue
                if domain=="fixed" or var.name.startswith(("jp_", "pj_", "jc_used_", "jc_kind_", "jc_occ_", "front_")):
                    bit = round(values.get(var.name,0))
                    m.chgVarLb(var,bit)
                    m.chgVarUb(var,bit)
        expression, aux = v.quadratic.objective_terms(x, values, fixed=domain=="fixed")
        m.setObjective(expression,"minimize")
        warm = v.quadratic.cell.attach(x, values|aux)
        checked(abs(m.getSolObjVal(warm)-before["secondary"])<EPS, "Warm score differs from physical replay")
        checked(m.addSol(warm), "SCIP rejected a verified incumbent")
        started = time.monotonic()
        # PySCIPOpt may hold Python's GIL throughout optimize(). An external clock also
        # survives a controller interruption while its adopted solver remains active.
        owner = psutil.Process()
        monitor = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--clock",
                                    str(clockfile), str(owner.pid), str(owner.create_time()), str(spent),
                                    str(allowance), str(time.time())], stdout=subprocess.DEVNULL)
        try:
            m.optimize()
        finally:
            monitor.terminate()
            monitor.wait()
        elapsed = time.monotonic()-started
        charge = min(allowance,spent+elapsed)
        save(clockfile,dict(used=charge))
        best = m.getBestSol()
        checked(best is not None and m.getStatus() not in ("infeasible","inforunbd","unbounded"), "SCIP lost a feasible input")
        stage = dict(base,status=str(m.getStatus()),nodes=m.getNTotalNodes(),native_lower=m.getDualbound(),
                     native_upper=m.getPrimalbound(),charged_solver_s=charge,native_s=m.getSolvingTime(),
                     sublevel_pairs=x.P,sublevel_cycles=x.Q)
        if m.getPrimalbound() >= before["secondary"]-EPS:
            result = dict(parent,stage=stage)
            save(folder/"result.json",result)
            return result
        candidate = x.result(solution=best)
        candidate["config"] = data["config"]
        observed = metrics(candidate)
        checked(abs(m.getPrimalbound()-observed["secondary"])<EPS and observed["cmax"]<=cap+EPS,"Native and physical readouts disagree")
        ans = {var.name:m.getSolVal(best,var) for var in variables}
        candidate["cmax"]=ans[x.cmax.name]=observed["cmax"]
        # The first boundary beyond the reduced cycle domain is a new inactive row in the original model.
        if x.Q < 2*sum(sum(z.values()) + z.get("2x2",0) for z in cfg.load_ports.values()):
            for c in cfg.chambers:
                ans[f"empty_boundary_{c}_{x.Q}"] = cfg.horizon
        proof = audit(candidate,ans)
        return receipt(folder,candidate,ans,proof,dict(stage=stage))
    finally:
        m.freeProb()


def worker(base,case,stop):
    row=table2_rows()[case]
    folder=base/case
    folder.mkdir(exist_ok=True,parents=True)
    anchors_,reference=anchors(case,row,folder)
    methods={}
    for arm,stages in STAGES.items():
        parent=anchors_["A"]
        history=[]
        for domain,budget in stages:
            dest=folder / arm / domain
            if (dest/"result.json").exists():
                result=restore(dest)
                checked(result["stage"]["input_sha256"]==parent["schedule_sha256"],"Changed stage parent")
            else:
                result=optimize(dest,parent,domain,budget,reference["g_B"],anchors_["A"])
                if stop:
                    return
            history.append(result["stage"])
            parent=result
        methods[arm]=dict(parent,history=history,handoff_sha256=anchors_["A"]["schedule_sha256"],
                          stage_A_stop="fresh makespan-only endpoint meets Table 2 gap before either cut selector is called",
                          actual_policy_calls=0,seed=1)
    save(folder/"done.json",dict(id=case,table2=reference,methods=anchors_|methods))


def publish(base):
    results=[read(base/k/"done.json") for k in CASES]
    rows=[]
    for r in results:
        for name,rec in r["methods"].items():
            m=rec["metrics"]
            p=rec["replay"]["physical"]
            checked(abs(m["cmax"]-p["f_A"])<EPS and abs(m["secondary"]-p["f_B"])<EPS,"Audit disagreement")
            rows.append(dict(id=r["id"],method=name,f_A=m["cmax"],f_B=m["secondary"],mean=m["mean_residence"],
                             spread=m["residence_range"],square_penalty=m["square_penalty"],clean_deficit=m["clean_deficit"],
                             schedule=rec["schedule"],schedule_sha256=rec["schedule_sha256"],
                             charged_solver_s=sum(s["charged_solver_s"] for s in rec["history"]) if "history" in rec else None))
        m=r["table2"]["metrics"]
        rows.append(dict(id=r["id"],method="Table2",f_A=m["cmax"],f_B=m["secondary"],mean=m["mean_residence"],
                         spread=m["residence_range"],square_penalty=m["square_penalty"],clean_deficit=m["clean_deficit"],
                         schedule=r["table2"]["schedule"],schedule_sha256=r["table2"]["schedule_sha256"],charged_solver_s=None))
    buf=io.StringIO(newline="")
    w=csv.DictWriter(buf,fieldnames=rows[0].keys())
    w.writeheader()
    w.writerows(rows)
    v.write(base/"endpoints.csv",buf.getvalue().encode("utf-8-sig"))
    save(base/"verified.json",results)


def supervise(base, cases):
    base.mkdir(parents=True,exist_ok=True)
    lock=(base/"controller.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:
        print("Existing foreground controller is active.",flush=True)
        return
    ident=dict(code=sha(Path(__file__)),single_code=sha(Path(single.__file__)),sources=v.sources(),grid=sha(GRID),primary=sha(OLD),cases=cases,
               seed=1,workers=2,stages=STAGES,
               recovery="Validated endpoints and stage receipts survive. Interrupted native trees restart from the stage input with the remaining allocation. The clock is sampled every 0.5 s.",
               timelimit="SCIP optimization wall-clock seconds, excluding model generation and replay",
               cpu="one SCIP/LP thread per solver, two independent cases",warm="same fresh scalar makespan-only schedule for both post-handoff methods")
    path=base/"protocol.json"
    if path.exists():
        checked(v.packed(read(path))==v.packed(ident),"Changed frozen protocol")
    else:
        save(path,ident)
    procs={}
    status=base/"status.json"
    carried=read(status)["elapsed_s"] if status.exists() else 0.
    begin=time.monotonic()
    while True:
        done=[]
        active=[]
        failed=[]
        times=[]
        for k in cases:
            f=base/k
            launch=f/"launch.json"
            prev=read(launch) if launch.exists() else {}
            if (f/"done.json").exists():
                done.append(k)
                if prev:
                    times.append((f/"done.json").stat().st_mtime-prev["started"])
                continue
            if prev and psutil.pid_exists(prev["pid"]):
                try:
                    if abs(psutil.Process(prev["pid"]).create_time()-prev["created"])<.1:
                        active.append(k)
                        continue
                except psutil.NoSuchProcess:
                    pass
            if k in procs and procs[k].poll() not in (None,0):
                failed.append(k)
                continue
            if len(active)>=2 or failed:
                continue
            f.mkdir(parents=True,exist_ok=True)
            args=[sys.executable,"-B","-u",str(Path(__file__).resolve()),"--worker",k,"--output",str(base)]
            with (f/"console.log").open("ab") as log:
                proc=subprocess.Popen(args,stdout=log,stderr=log)
            procs[k]=proc
            save(launch,dict(pid=proc.pid,created=psutil.Process(proc.pid).create_time(),started=time.time()))
            active.append(k)
        elapsed=carried+time.monotonic()-begin
        # Cases get larger down the queue. Native budgets are 36 s per case; model generation and replays add time.
        estimates=[]
        for k in cases:
            if k in done: continue
            scale={"A":1,"B":1.1,"C":1.4,"D":2.}[k[0]]
            estimate=scale*max(38.,statistics.median(times) if times else 55.)
            since=time.time()-read(base/k/"launch.json")["started"] if k in active else 0.
            estimates.append(max(3.,estimate-since))
        eta=max(max(estimates,default=0.),sum(estimates)/2)
        s=dict(completed=done,failed=failed,active=active,elapsed_s=elapsed,estimated_total_s=elapsed+eta,
               estimated_remaining_s=eta,basis="two workers; 36 s maximum optimizer time per case plus historical replay/build estimate, updated from current completions and size")
        save(status,s)
        print(f"{len(done)}/{len(cases)} done, {len(failed)} failed, active {active}, elapsed {elapsed:.0f}s, total ~{elapsed+eta:.0f}s, remaining ~{eta:.0f}s",flush=True)
        if failed:
            raise RuntimeError(f"See worker logs: {failed}")
        if len(done)==len(cases):
            if tuple(cases)==CASES:
                publish(base)
            return
        time.sleep(3)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=CASES)
    parser.add_argument("--output",type=Path,default=OUT)
    parser.add_argument("--stop-after-stage",action="store_true")
    parser.add_argument("--clock",nargs=6)
    args=parser.parse_args()
    if args.clock:
        filename,pid,born,prior,limit,since=args.clock
        while psutil.pid_exists(int(pid)):
            try:
                if abs(psutil.Process(int(pid)).create_time()-float(born))>.1:
                    break
            except psutil.NoSuchProcess:
                break
            save(Path(filename),dict(used=min(float(limit),float(prior)+time.time()-float(since))))
            time.sleep(.5)
    elif args.worker:
        worker(args.output.resolve(),args.worker,args.stop_after_stage)
    else:
        supervise(args.output.resolve(),CASES)
