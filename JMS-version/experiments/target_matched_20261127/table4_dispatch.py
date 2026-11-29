"""Resume the registered Table 4 workers. The original Table 5 instance has its own queue."""
import tempfile
import os
import time
import uuid
from pathlib import Path
from unittest.mock import patch
import controller as engine
from fast_dispatch import initial_priority_control


def record_admission_policy(destination, lanes, ref_lanes):
    """Called by registration after the supervisor has acquired the sole writer lock."""
    here = Path(__file__).resolve().parent
    session = uuid.uuid4().hex
    registration = dict(
        session=session, pid=os.getpid(), registered_at=engine.timestamp(time.time()),
        transport="table4_dispatch.py", frozen_worker="controller.py",
        programs={name: engine.sha(here/name) for name in ("table4_dispatch.py","fast_dispatch.py","controller.py")},
        original_manifest_sha256=engine.sha(destination/"manifest.json"),
        total_lanes=lanes, reference_lanes=ref_lanes, initial_priority_lanes=1,
        initial_minimum_available_gib=2, verified_scope_sha256=engine.sha(destination/"table4_scope.json"),
    )
    engine.save(destination/"dispatch"/"sessions"/(session+".json"),registration)
    engine.save(destination/"dispatch"/"current.json",registration)


def run():
    out=engine.OUTPUT.resolve()
    registered=engine.read(out/"manifest.json")
    original_register=engine.register
    all_cells=engine.budget_jobs()
    selected=[cell for cell in all_cells if cell[1] in engine.TABLE4]

    continuing_cases = tuple(key for key in engine.CASES if not key.startswith("n16_"))
    continuing = [cell for cell in selected if cell[0] in continuing_cases]
    original_save = engine.save
    def save_progress(path, data):
        if path == out / "status.json":
            data = dict(data, refs_expected=len(continuing_cases) * len(engine.SEEDS),
                        active_cases=list(continuing_cases), warm16_campaign="table4_warm16_20261128")
        original_save(path, data)

    def verify_scope(destination, lanes, ref_lanes):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(engine,"budget_jobs",return_value=all_cells):
                original_register(Path(tmp),lanes,ref_lanes)
            if engine.data_sha(engine.read(Path(tmp)/"manifest.json"))!=engine.data_sha(registered):
                raise ValueError("Original worker inputs or fingerprints changed")
        if len(selected)!=60:
            raise ValueError("Expected four controls, three seeds and five Table 4 cases")
        scope=dict(cells=[list(c) for c in selected],original_manifest_sha256=engine.sha(out/"manifest.json"),
                   table5="table5_original_matched_20261127",table5_case="D_n4_mixed_H10")
        path=destination/"table4_scope.json"
        if path.is_file() and engine.read(path)!=scope:
            raise ValueError("Existing scope differs")
        engine.save(path,scope)
        for cell in all_cells:
            if cell in selected:
                continue
            folder=out/"cells"/engine.cell_name(cell)
            statefile=folder/"state.json"
            if not statefile.exists():
                continue
            state=engine.read(statefile)
            if state.get("active"):
                proc=engine.process_for(folder,state["active"])
                engine.io.stop(proc)
                ref=engine.read(out/"targets"/f"{cell[0]}__s{cell[2]}.json")
                engine.settle(folder,state,"pause",ref)
        record_admission_policy(destination, lanes, ref_lanes)

    with (patch.object(engine,"register",verify_scope), patch.object(engine,"budget_jobs",return_value=continuing),
          patch.object(engine,"CASES",continuing_cases), patch.object(engine,"save",save_progress)):
        supervisor = initial_priority_control(engine.control)
        def print_progress(line, **kwargs):
            print(line.replace("/15 | controls", f"/{len(continuing_cases)*len(engine.SEEDS)} | controls"), **kwargs)
        supervisor.__globals__["print"] = print_progress
        return supervisor(out,registered["comparator_lanes"],registered["max_new_references"])


if __name__=="__main__":
    raise SystemExit(run())
