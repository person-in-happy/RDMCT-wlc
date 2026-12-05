"""Replay historical Table 2 candidates in the current instances; keep the original campaign immutable."""
import gzip
import json
import os
from collections import Counter
from dataclasses import asdict
from pathlib import Path
import re
import sys
import time

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
ROOT = JMS.parent
BASE = JMS / "results/table2_large_20261201"
OUT = JMS / "results" / HERE.name
sys.path.insert(0, str(HERE.parent / "table2_large_20261201"))
from campaign import GAPS, B_SECONDS, archive, budget_call, gap, packed, read, restore, save, sha
from large_endpoints import fixed_secondary, make_config
from audit_large import audit_schedule, audit_structure

CONFIG = {f"n{n}_{r}": json.loads(packed(asdict(make_config(n, r))))
          for n in (50, 75, 100) for r in ("4x1", "2x2", "mixed")}
TARGET = {packed(cfg["load_ports"]): case for case, cfg in CONFIG.items()}
ALLOWED = {"cleaning_interval", "horizon", "dummy_count"}


def source_doc(path):
    data = path.read_bytes()
    if path.suffix == ".gz":
        data = gzip.decompress(data)
    return json.loads(data), sha(data)


def extract(path, target):
    doc, key = source_doc(path)
    old = doc["config"]
    changes = {k: [old.get(k), target.get(k)] for k in set(old) | set(target)
               if old.get(k) != target.get(k)}
    if set(changes) - ALLOWED:
        raise ValueError("configuration differs in " + ", ".join(sorted(set(changes)-ALLOWED)))
    if not all(k in doc for k in ("pairs", "cycles", "events", "jobs", "cmax")):
        raise ValueError("not a physical schedule")
    # Only take decisions and physical clocks. Remove all obsolete original solver status/bounds.
    witness = {k: doc[k] for k in ("schema", "solutions", "product_encoding", "events", "jobs",
                                     "pairs", "cycles", "cmax") if k in doc}
    witness.update(config=target, primary_bound=None, primary_gap=None, original_model_check=False,
                   global_optimality_claim=False, model_scope="historical_physical_replay_at_target_settings")
    return witness, key, changes


def inventory():
    found, matching = [], []
    counters = Counter()
    by_case = Counter()
    rejected_configs = Counter()
    seen = {}
    header_key = re.compile(rb'"load_ports"\s*:\s*')
    excluded = {".git", ".solver_env", "node_modules", "__pycache__"}
    for cur, dirs, names in os.walk(ROOT):
        dirs[:] = sorted(d for d in dirs if d not in excluded and not d.startswith("table2_large_"))
        for name in sorted(names):
            if not name.endswith((".json", ".json.gz")):
                continue
            p = Path(cur) / name
            if p.stat().st_size < (3500 if name.endswith(".gz") else 50000):
                continue
            counters["checked_headers"] += 1
            with (gzip.open(p, "rb") if name.endswith(".gz") else p.open("rb")) as f:
                head = f.read(4096)
            loc = header_key.search(head)
            if not loc:
                continue
            try:
                ports, _ = json.JSONDecoder().raw_decode(head[loc.end():].decode("utf-8", errors="ignore"))
                n = sum(sum(v.values()) for v in ports.values())
            except (AttributeError, TypeError, ValueError):
                continue
            if n not in (50, 75, 100):
                continue
            counters[f"matching_size_{n}"] += 1
            case = TARGET.get(packed(ports))
            if not case:
                rejected_configs[f"{n}/{sum(v.get('4x1',0) for v in ports.values())} full"] += 1
                continue
            # Content-addressed exports often occur in multiple experiment mirrors.
            name_key = p.name if re.fullmatch(r"[0-9a-f]{64}\.json\.gz", p.name) else None
            if name_key is not None and name_key in seen:
                counters["mirrored_content_address_names"] += 1
                continue
            try:
                w, key, diff = extract(p, CONFIG[case])
            except (ValueError, TypeError, KeyError, UnicodeError) as e:
                counters["other_or_incompatible_schema"] += 1
                continue
            if name_key:
                seen[name_key] = key
            rel = p.relative_to(ROOT).as_posix()
            by_case[case] += 1
            matching.append(dict(case=case, source=rel, source_sha256=key, declared_f_A=w["cmax"], changes=diff))
    for case in CONFIG:
        best = None
        by_sha = {}
        for rec in sorted((v for v in matching if v["case"] == case), key=lambda v: (v["declared_f_A"], v["source"])):
            if best and rec["declared_f_A"] > best["audit"]["f_A"] + 1e-5:
                rec["disposition"] = "slower declared makespan than replayed candidate"
                continue
            if rec["source_sha256"] in by_sha:
                rec["disposition"] = "duplicate independently read content"
                continue
            by_sha[rec["source_sha256"]] = True
            w, key, diff = extract(ROOT / rec["source"], CONFIG[case])
            try:
                a = audit_schedule(w, CONFIG[case])
            except (AssertionError, ValueError, KeyError) as e:
                rec.update(disposition="replay_rejected", reason=str(e)[:300])
                continue
            rec.update(disposition="replayed", f_A=a["f_A"], f_B=a["f_B"])
            if best is None or (a["f_A"], a["f_B"]) < (best["audit"]["f_A"], best["audit"]["f_B"]):
                best = dict(source=rec["source"], source_sha256=key, changes=diff, audit=a)
        baseline = read(BASE / case / "grid.json")[0]
        if best:
            w, key, diff = extract(ROOT / best["source"], CONFIG[case])
            best["schedule_sha256"] = archive(OUT / case, w)
        found.append(dict(case=case, same_instance_files=by_case[case], best=best,
                          primary_lower=baseline["primary_lower"], main_f_A=baseline["handoff_f_A"],
                          main_handoff_sha256=baseline["handoff_sha256"]))
    save(OUT / "inventory.json", dict(
        scope="Workspace JSON or JSON.GZ physical exports with load_ports in first 4096 bytes. "
              "Minimum file size 50000 uncompressed or 3500 compressed. Excluded current Table 2 campaigns. "
              "Content-addressed mirrors collapsed by name. Larger declared makespans screened after first valid upper bound.",
        counts=counters, mismatched_port_headers=rejected_configs, files=matching, cases=found))
    return found


def run():
    import msvcrt
    OUT.mkdir(parents=True, exist_ok=True)
    lock = (OUT / "runner.lock").open("a+b")
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print("Transfer runner already active. Read status.json.", flush=True)
        return
    since = time.monotonic()
    jobs = []
    # Historical grid files are inputs. Do not use an incomplete baseline.
    signature = dict(code=sha(Path(__file__).read_bytes()), inputs={p.name: sha(p.read_bytes()) for p in
        (HERE.parent/"table2_large_20261201"/f for f in ("campaign.py", "large_endpoints.py", "audit_large.py"))},
        reference_protocol=sha((BASE / "protocol.json").read_bytes()),
        baseline_grids={k:sha((BASE/k/"grid.json").read_bytes()) for k in CONFIG}, B_seconds=B_SECONDS,
        g_B=GAPS, concurrency=1, solver_threads=1)
    signature = json.loads(packed(signature))
    contract = OUT / "protocol.json"
    if contract.exists() and read(contract) != signature:
        raise ValueError("Transfer contract differs from the saved run.")
    save(contract, signature)
    def report(stage, completed, total, durations):
        elapsed = time.monotonic() - since
        est = ((sum(durations) / len(durations)) if durations else B_SECONDS) * (total-completed)
        status = dict(stage=stage, completed=completed, total=total, failed=0, elapsed_s=elapsed,
                      estimated_total_s=elapsed+est, estimated_remaining_s=est,
                      estimate_basis="mean measured completed runtimes" if durations else "per-cell 90s serial solver allowance")
        save(OUT / "status.json", status)
        print(f"{stage}: {completed}/{total}; failed 0; elapsed {elapsed:.1f}s, ETA {est:.1f}s", flush=True)
    print("Scanning/replaying candidate archives for 9 instances",flush=True)
    manifest = OUT/"inventory.json"
    cases = read(manifest)["cases"] if manifest.exists() else inventory()
    for case in cases:
        best = case["best"]
        if best and best["audit"]["f_A"] < case["main_f_A"]-1e-5:
            jobs.extend((case, gb) for gb in GAPS)
    results, durations = [], []
    for i,(row, gb) in enumerate(jobs):
        name=row["case"]
        folder=OUT/name
        file=folder/f"gap_{gb}.json"
        parent=restore(folder,row["best"]["schedule_sha256"])
        if file.exists():
            record=read(file)
            chosen=restore(folder,record["schedule_sha256"])
            audit_schedule(chosen, CONFIG[name])
            audit_structure(parent,chosen)
        else:
            report(name + " " + str(gb), i, len(jobs), durations)
            outcome=budget_call(folder,f"fixed_{gb}",B_SECONDS,lambda t:fixed_secondary(parent,gb,t))
            if outcome is None:
                outcome=parent,dict(lower=0.0,stop_reason="interruption consumed wall allowance",wall_seconds=B_SECONDS)
            chosen,meta=outcome
            audit=audit_schedule(chosen, CONFIG[name])
            structure=audit_structure(parent,chosen)
            if audit["f_B"]>row["best"]["audit"]["f_B"]+1e-5:
                raise ValueError("Regressed beyond the parent process objective")
            record=dict(case=name, g_B=gb, parent_sha256=row["best"]["schedule_sha256"],
                        schedule_sha256=archive(folder,chosen), f_A=audit["f_A"], f_B=audit["f_B"],
                        fixed_B_lower=meta["lower"], fixed_B_gap=gap(audit["f_B"],meta["lower"]),
                        stop=meta["stop_reason"], audit=audit, structure=structure, detail=meta)
            save(file,record)
        results.append({k:v for k,v in record.items() if k not in ("audit","structure","detail")})
        durations.append(record["detail"]["wall_seconds"])
    save(OUT/"summary.json", dict(cases=cases, fixed_secondary=results,
                                 inventory_sha256=sha(manifest.read_bytes())))
    report("complete",len(jobs),len(jobs),durations)


if __name__ == "__main__":
    run()
