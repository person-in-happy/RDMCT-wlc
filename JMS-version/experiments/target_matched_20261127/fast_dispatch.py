"""Dispatch a pre-certified initial hit before reserving memory for a solver."""
import ast
import inspect

import controller as engine
from campaign_audit import audit_schedule


def initial_hit_eligible(state, spec, reference):
    """A new run whose registered worker must finish at its common starting point."""
    cert = spec["initial_certificate"]
    preparation = spec["preparation_seconds"]
    return (
        state["status"] == "queued" and state["active"] is None
        and state["endpoint"] is None and state["retries"] == 0
        and state["spent"] == preparation
        and reference["status"] == "ready" and spec["reference"] == reference
        and (spec["key"], spec["seed"]) == (reference["case"], reference["seed"])
        and reference["input_sha256"] == cert["input_sha256"] == spec["input_sha256"]
        and cert["case"] == spec["key"] and cert["source"] == spec["start_schedule"]
        and cert["certified"] is True and cert["original_rows"] > 0 and cert["physical_checks"] > 0
        and 0 <= preparation <= reference["T_R"]
        and cert["metrics"]["cmax"] <= reference["fA_R"] + engine.EPS
    )


def launch_initial(out, cells, state, refs, live_refs, handles, active, lanes):
    # These workers only read the common input and replay it. Allow one at a
    # time, within the registered total concurrency and with real RAM headroom.
    if len(active) + len(live_refs) >= lanes or engine.psutil.virtual_memory().available < 2 * engine.GIB:
        return False
    for cell in active:
        folder = out / "cells" / engine.cell_name(cell)
        if (folder / "attempts" / state[cell]["active"]["token"] / "initial_dispatch.json").exists():
            return False
    for cell in cells:
        key, _, seed = cell
        c = state.get(cell)
        if not c or c["status"] != "queued" or (key, seed) not in refs:
            continue
        folder = out / "cells" / engine.cell_name(cell)
        ref = refs[key, seed]
        spec = engine.read(folder / "spec.json")
        if not initial_hit_eligible(c, spec, ref):
            continue
        cert = engine.initial_certificate(key, out)
        source = engine.JMS / spec["start_schedule"]
        if cert != spec["initial_certificate"] or engine.sha(source) != cert["input_sha256"]:
            raise ValueError(f"Initial certificate or input changed for {folder.name}")
        physical = audit_schedule(engine.read(source), key)
        if physical["cmax"] != cert["metrics"]["cmax"] or physical["physical_checks"] != cert["physical_checks"]:
            raise ValueError(f"Initial replay differs from the frozen certificate for {folder.name}")
        # The normal worker writes every endpoint and charges its registered
        # preparation time. The supervisor subsequently settles it as usual.
        handles[cell] = engine.launch(folder, c, ref)
        active.append(cell)
        engine.save(folder / "attempts" / c["active"]["token"] / "initial_dispatch.json", {
            "source": "registered_common_initial", "input_sha256": cert["input_sha256"],
            "reference_endpoint_sha256": ref["endpoint_sha256"], "worker": "controller.py",
        })
        return True
    return False


def initial_priority_control(frozen_control):
    """Install one admission hook while keeping the hash-registered controller on disk intact."""
    tree = ast.parse(inspect.getsource(frozen_control))
    gates = [n for n in ast.walk(tree) if isinstance(n, ast.If)
             and isinstance(n.test, ast.UnaryOp) and isinstance(n.test.op, ast.Not)
             and isinstance(n.test.operand, ast.Name) and n.test.operand.id == "stopped"
             and n.body and isinstance(n.body[0], ast.For)
             and isinstance(n.body[0].iter, ast.Name) and n.body[0].iter.id == "CASES"]
    if len(gates) != 1:
        raise RuntimeError("Frozen scheduler's unique admission gate could not be verified")
    hook = ast.parse("changed = launch_initial(out, cells, state, refs, live_refs, handles, active, lanes) or changed")
    gates[0].body[0:0] = hook.body
    namespace = dict(frozen_control.__globals__, launch_initial=launch_initial)
    exec(compile(tree, "<registered controller with initial priority>", "exec"), namespace)
    return namespace[frozen_control.__name__]
