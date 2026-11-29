"""Interrupt and adopt a warm 16-wafer control in an isolated directory."""
from pathlib import Path
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from unittest.mock import patch

import queue16 as q
import warm_inputs
import warm_reference
from reference_driver import file_retries


class InterruptedSupervisor(Exception):
    pass


def orphan(out):
    """Real process/PID/token lookup, with one transient identity-file sharing violation."""
    pair = ("n16_h3",2)
    root, casefile = q.paths(out,pair)
    folder, token = casefile.parent, "isolated-orphan-token"
    attempt = folder/"attempts"/token
    a = dict(token=token,started=time.time(),prior=0.,deadline=time.time()+30.)
    record = dict(state="running",stage="A",active=a,last_improvement_seconds=0.,processed=[])
    q.engine.save(casefile,record)
    cmd = [sys.executable,"-c","import time; time.sleep(30)",str(q.HERE/"warm_reference.py"),
           "--worker",str(folder),token]
    child = subprocess.Popen(cmd)
    try:
        proc = q.psutil.Process(child.pid)
        q.engine.save(attempt/"identity.json",dict(pid=child.pid,created=proc.create_time()))
        until=time.monotonic()+5
        while True:
            drivers,workers = q.reference_activity(out)
            if pair in workers or time.monotonic()>=until:
                break
            time.sleep(.1)
        assert pair not in drivers and workers[pair]=={token}
        other = ("n16_h10",2)
        states = {p:{} for p in q.PAIRS}
        states[pair]=record
        reserved = q.reference_load(states,{other:object()},workers,{},time.time())
        assert reserved=={pair:1,other:1}, reserved
        # The next admission cycle must reattach the orphan before starting any new reference.
        class DriverAdopted(Exception):
            pass
        def required_adoption(output, current, base):
            assert current==pair and base==root and output==out
            raise DriverAdopted
        with (patch.object(q,"register"),patch.object(warm_inputs,"warm_spec",return_value={}),
              patch.object(q,"reference_activity",return_value=({other:object()},workers)),
              patch.object(q,"start_driver",required_adoption)):
            try:
                q.control(out)
            except DriverAdopted:
                pass
            else:
                raise AssertionError("Expected same-token orphan reattachment")
        native_read=warm_reference.runner.read
        failures=[]
        def busy_once(path):
            if path.name=="identity.json" and not failures:
                failures.append(path)
                raise PermissionError("simulated short Windows sharing violation")
            return native_read(path)
        def finish_existing(folder, c, reason, end):
            assert reason=="returned" and c["active"]["token"]==token and c["active"]["deadline"]==a["deadline"]
            c.update(state="completed",active=None)
        q.engine.save(attempt/"finish.json",dict(outcome="returned",ended=time.time()))
        with (patch.object(warm_reference,"initialize",return_value=record),
              patch.object(warm_reference.runner,"read",busy_once),file_retries(warm_reference,warm_reference.runner),
              patch.object(warm_reference,"launch",side_effect=AssertionError("duplicated worker")),
              patch.object(warm_reference,"settle",finish_existing)):
            assert warm_reference.run(*pair,output=out)==0
        assert failures and child.poll() is None
    finally:
        child.terminate()
        child.wait(5)
    print("Verified exact-PID orphan adoption, transient identity read, and the two-slot admission bound.")


def check(out):
    case, seed = "n16_h3", 1
    spec = warm_inputs.warm_spec(case)
    value = spec["start_score"]["cmax"]
    ref = dict(status="ready", case=case, seed=seed, input_sha256=spec["input_sha256"],
               fA_R=value, T_R=10., endpoint_sha256="isolated-fixture")
    folder, statefile = q.paths(out, (case, seed))
    q.engine.save(statefile, dict(state="completed"))
    original_launch = q.engine.launch
    def interrupt_after_launch(*args):
        original_launch(*args)
        raise InterruptedSupervisor
    with (patch.object(q, "CASES", (case,)), patch.object(q, "PAIRS", ((case, seed),)),
          patch.object(warm_inputs, "warm_spec", return_value=spec),
          patch.object(warm_reference, "read_reference", return_value=ref)):
        with patch.object(q.engine, "launch", interrupt_after_launch):
            try:
                q.control(out)
            except InterruptedSupervisor:
                pass
            else:
                raise AssertionError("Expected a supervisor interruption")
        first = out/"cells"/q.engine.cell_name((case,q.engine.TABLE4[0],seed))
        assert q.engine.read(first/"state.json")["active"]["token"]
        assert q.control(out) == 0
        assert q.control(out) == 0
    for method in q.engine.TABLE4:
        cell = out/"cells"/q.engine.cell_name((case,method,seed))
        result = q.engine.read(cell/"result.json")
        q.check_result(cell, result, ref)
        assert len(list((cell/"attempts").iterdir())) == 1
        assert result["stop_reason"] == "initial_hit" and result["elapsed_seconds"] == spec["preparation_seconds"]
        assert result["metrics"]["secondary"] == spec["start_score"]["secondary"]
    print("Verified four original paired workers, endpoint provenance, warm-start charge and duplicate-free adoption.")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        check(Path(tmp)/"controls")
        orphan(Path(tmp)/"orphan")
