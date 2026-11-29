"""Exercise the four original workers and supervisor recovery in an isolated temporary directory."""
from contextlib import ExitStack
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import controller as engine
from fast_dispatch import initial_hit_eligible, initial_priority_control


class InterruptedForCheck(Exception):
    pass


def check(out):
    case = "n2_h3"
    cells = [(case, method, 1) for method in engine.TABLE4]
    source = engine.OUTPUT
    official = engine.read(source/"targets"/f"{case}__s1.json")
    spec = engine.read(source/"cells"/engine.cell_name(cells[0])/"spec.json")
    cert = spec["initial_certificate"]
    initial = cert["metrics"]["cmax"]
    prep = spec["preparation_seconds"]
    fresh = dict(status="queued", active=None, spent=prep, endpoint=None, retries=0)
    # A fixture reference equals the true common initial. Never publish this simulated target.
    fixture = dict(official, fA_R=initial, f_A=initial)
    fixture_spec = dict(spec, reference=fixture)
    assert not initial_hit_eligible(fresh, spec, official)
    assert initial_hit_eligible(fresh, fixture_spec, fixture)
    for changes in [dict(spent=prep+1), dict(status="running"), dict(endpoint="x"), dict(retries=1)]:
        assert not initial_hit_eligible(dict(fresh, **changes), fixture_spec, fixture)
    assert not initial_hit_eligible(fresh, fixture_spec, dict(fixture, seed=2))
    for path in [source/"initials"/case/"certificate.json", source/cert["record"]]:
        dest = out/path.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
    engine.save(out/"reference"/case/"case.json", dict(state="completed"))

    workers = []
    launch, save = engine.launch, engine.save

    def tracked_launch(*args):
        process = launch(*args)
        workers.append(process)
        return process

    def interrupt_once(path, value):
        save(path, value)
        if path.name == "initial_dispatch.json":
            raise InterruptedForCheck

    with ExitStack() as stack:
        overrides = dict(register=lambda *args: None, budget_jobs=lambda: cells, CASES=(case,),
                         SEEDS=(1,), read_reference=lambda *args, **kw: fixture, launch=tracked_launch,
                         reference_pids=lambda *args: {}, reference_root=lambda *args: out/"reference")
        for name, value in overrides.items():
            stack.enter_context(patch.object(engine, name, value))
        stack.enter_context(patch.object(engine.psutil, "virtual_memory",
                                         return_value=SimpleNamespace(available=3*engine.GIB)))
        try:
            with patch.object(engine, "save", interrupt_once):
                initial_priority_control(engine.control)(out, 2, 1)
            raise AssertionError("Expected a supervisor interruption while the first worker is live")
        except InterruptedForCheck:
            assert engine.read(out/"cells"/engine.cell_name(cells[0])/"state.json")["status"] == "running"
        assert initial_priority_control(engine.control)(out, 2, 1) == 0
        assert initial_priority_control(engine.control)(out, 2, 1) == 0
    for process in workers:
        process.wait(10)
    assert len(workers) == len(cells)
    for cell in cells:
        folder = out/"cells"/engine.cell_name(cell)
        result = engine.read(folder/"result.json")
        record = engine.io.endpoint(folder, result["endpoint"])["record"]
        assert result["elapsed_seconds"] == prep and result["stop_reason"] == "initial_hit"
        assert all(result["metrics"][key] == value for key, value in cert["metrics"].items())
        assert record["native_validation"]["checked_original_rows"] == cert["original_rows"]
        assert len(list((folder/"attempts").iterdir())) == 1
    print("Verified all four original workers, the shared input, target, time, and duplicate-free recovery.")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        check(Path(folder))
