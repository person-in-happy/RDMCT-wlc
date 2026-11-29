"""Original Table 5 equipment and archived seed-specific SPBS preparations."""
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
LEX = HERE.parent / "lex_campaign_20261127"
MATCHED = HERE.parent / "target_matched_20261127"
BASE = JMS / "results/four_gap_ablation_20261123"
OUT = JMS / "results/table5_original_matched_20261127"
KEY = "n4_h10"
SEEDS = (1, 2, 3)
ARMS = ("no_rerank", "no_spbs", "hem", "scip_default")
sys.path[:0] = [str(LEX), str(MATCHED)]
import runner as long
import solver as lex
from extended_model import Integrated as Extended, PjobModel
from phases import Config, normalize_schedule
from campaign_audit import CASES, audit_schedule
from runner import read, save, sha


class Original(PjobModel):
    # This is exactly the front-first Model D. Reuse only the square-score expression.
    minimize_process_score = Extended.minimize_process_score
    product_first = {}  # Native row replay iterates the optional unload directions.


def physical(schedule):
    if any(e["name"].startswith("rot_priority_") for e in schedule["events"]):
        raise ValueError("Terminal product-priority rotation is outside the original Table 5 domain")
    CASES[KEY] = (4, 10, 397)
    return audit_schedule(schedule, KEY)


def spec(seed, method, *, raw=False):
    protocol = read(JMS/"results/table5_one_percent_20261124/protocol.json")
    proof_dir = BASE/"runs/s1_projection/0p01pct"
    proof = proof_dir/"handoff.json"
    if (sha(proof)!=protocol["proof"] or sha(proof_dir/"projection/solver.log")!=protocol["proof_log"]
            or read(proof)["record"]["lower"] != 397 or read(proof)["record"]["status"] != "OPTIMAL"):
        raise ValueError("Old Table 5 common primary certificate differs")
    raw = raw or method=="no_spbs"
    source = BASE/"inputs"/f"s{seed}"/("raw" if raw else "prepared")
    attestation = source/"primary.json"
    assignment = source/"assignment.json.gz"
    schedule = source/"schedule.json"
    rec = read(attestation)
    doc = read(schedule)
    expected = protocol["inputs"][f"{seed}/"+("no_spbs" if raw else "full")]
    if (sha(assignment)!=expected or expected!=rec["assignment_sha256"] or sha(schedule)!=rec["schedule_sha256"]
            or not rec["replay"]["valid"] or rec["rows"]!=71940
            or doc["config"]["horizon"]!=10000 or doc["config"]["cleaning_interval"]!=10):
        raise ValueError("Old Table 5 input or native certificate differs")
    score = physical(doc)
    return dict(key=KEY, n=4, h=10, seed=seed, training_seed=1, start_score=score,
                config=doc["config"], start_schedule=schedule.relative_to(JMS).as_posix(),
                start_assignment=assignment.relative_to(JMS).as_posix(),
                input_sha256=sha(schedule), start_assignment_sha256=expected, source_record=str(attestation),
                preparation_seconds=rec["record"]["seconds"], preparation_sha256=sha(attestation),
                cached_spbs=not raw, method=method, lb_A=397., lb_B=3., proof_sources=[sha(proof)],
                program_sources={"table5_adapter":sha(Path(__file__))}, memory_mib=10000)


def configure():
    lex.Integrated = Original
    original_spbs = lex._spbs
    def use_prepared_or_search(archive, deadline):
        if archive.spec.get("cached_spbs"):
            archive.details.update(spbs_completed=True, archived_preparation=archive.spec["source_record"])
            archive.publish("verified_cached_spbs")
            return
        return original_spbs(archive, deadline)
    lex._spbs = use_prepared_or_search
    lex.SCOPES.update(A="original Table 5 front-first model, unrestricted under incumbent cap",
                      B2="fixed structure, free event timing, resource order and hands; front-first unload",
                      B3="original Table 5 front-first model, unrestricted under protected makespan")
    CASES[KEY] = (4, 10, 397)


def native_certificate(doc, case_spec):
    sys.path.insert(0,str(HERE.parent/"table4_comparators_20261127"))
    import native_audit
    native_audit.Integrated=Original
    session=native_audit.NativeSession(case_spec["config"])
    try:
        measured=physical(doc)
        canon=normalize_schedule(session.cfg,doc)
        canon["cmax"]=measured["cmax"]
        _, rows=session.validate(canon,measured)
        return rows, measured
    finally:
        session.close()


def reference(seed, output=OUT):
    folder=output/"references"/f"s{seed}"/KEY
    statefile=folder/"case.json"
    if not statefile.is_file() or read(statefile)["state"]!="completed":
        return None
    state=read(statefile)
    case_spec=spec(seed,"full")
    if read(folder/"spec.json")!=case_spec or state["budgets"]!={"latest_A_handoff_s":3600,"case_wall_s":5400}:
        raise ValueError("Reference inputs/budget changed")
    elapsed=state["elapsed_seconds"]
    if abs(sum(s["elapsed_seconds"] for s in state["stages"].values())-elapsed)>.1:
        raise ValueError("Reference active time differs from stage ledger")
    for stage in state["stages"].values():
        if stage.get("endpoint"):
            rec=long.load_endpoint(folder,stage["endpoint"])["record"]
            if rec["target_gap"]!=0 or rec["stall_nodes"]!=-1:
                raise ValueError("Non-registered stopping policy")
    ptr=state["final_endpoint"]
    meta=long.load_endpoint(folder,ptr)
    endpoint=folder/ptr
    schedule=endpoint.with_name("schedule.json.gz")
    doc=read(schedule)
    cache=output/"targets"/f"{KEY}__s{seed}.json"
    if cache.is_file():
        r=read(cache)
        if (r["endpoint_sha256"]!=sha(endpoint) or r["schedule_sha256"]!=sha(schedule)
                or r["case_sha256"]!=sha(statefile) or r["input_sha256"]!=case_spec["input_sha256"]):
            raise ValueError("Changed archived reference")
        return r
    rows,m=native_certificate(doc,case_spec)
    if any(abs(m[k]-meta["record"]["metrics"][k])>2e-4 for k in ["cmax","secondary"]):
        raise ValueError("Native endpoint and raw physical scores differ")
    r=dict(case=KEY,seed=seed,status="ready",f_A=m["cmax"],f_B=m["secondary"],T_R=elapsed,
           fA_R=m["cmax"],elapsed_seconds=elapsed,registered_latest_handoff_seconds=3600,
           registered_total_budget_seconds=5400,input_sha256=case_spec["input_sha256"],
           endpoint_sha256=sha(endpoint),schedule_sha256=sha(schedule),case_sha256=sha(statefile),
           endpoint=str(endpoint),schedule_path=str(schedule),native_validation=rows,
           physical_checks=m["physical_checks"],equipment="Table 5 original front-first Pjob Model D")
    save(cache,r)
    return r
