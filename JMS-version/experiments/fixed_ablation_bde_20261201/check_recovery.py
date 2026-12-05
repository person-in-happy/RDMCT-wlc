"""Exercise the production supervisor with an isolated, short-lived worker process."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import campaign as c


def until(fn):
    start = time.monotonic()
    while time.monotonic() - start < 30:
        value = fn()
        if value:
            return value
        time.sleep(.08)
    raise RuntimeError("Isolated supervisor test timed out")


def supervise(root):
    c.CASES, c.SEEDS, c.ARMS, c.SLOTS, c.POLL = ("B6",), (1,), ("full", "scip"), 1, .08
    c.WORKER = root / "fixture.py"
    c.enable(root, ["B6"])
    with c.locked(root / "controller.lock"):
        c.supervise(root)


def run():
    with tempfile.TemporaryDirectory(prefix="fixed-ablation-recovery-") as temporary:
        root = Path(temporary)
        fixture = root / "fixture.py"
        fixture.write_text(
            "import hashlib,json,pathlib,sys,time\n"
            "arg=lambda k: sys.argv[sys.argv.index(k)+1]\n"
            "c,a,s=arg('--case'),arg('--arm'),int(arg('--seed'))\n"
            "p=pathlib.Path(arg('--base'))/'cells'/f'{c}__s{s}__{a}'\n"
            "raw=b'isolated supervisor fixture'\n"
            "(p/'endpoint.dat').write_bytes(raw)\n"
            "time.sleep(2)\n"
            "(p/'result.json').write_text(json.dumps(dict(case=c,arm=a,seed=s,f_A=1,f_B=1,"
            "schedule_path='endpoint.dat',schedule_sha256=hashlib.sha256(raw).hexdigest())))\n",
            encoding="utf-8")
        argv = [sys.executable, "-B", "-u", str(Path(__file__).resolve()), "--isolated", temporary]
        with (root / "supervisor.log").open("ab") as stream:
            def launch():
                return subprocess.Popen(argv, stdout=stream, stderr=subprocess.STDOUT)
            supervisor = launch()
            key = "B6__s1__full"
            first = until(lambda: c.read(root / "workers.json", {}).get(key))
            until(lambda: (root / "cells"/key/"endpoint.dat").exists())
            supervisor.terminate()
            supervisor.wait(timeout=10)
            restarted = launch()
            same = until(lambda: c.read(root / "status.json", {}).get("active", {}).get(key))
            assert first["pid"] == same["pid"]
            assert restarted.wait(timeout=30) == 0
            state = c.read(root / "status.json")
            assert state["completed"] == 2 and state["failed"] == 0 and state["remaining_s"] == 0
            fingerprints = {p: p.read_bytes() for p in root.glob("cells/*/result.json")}
            assert launch().wait(timeout=15) == 0
            assert c.read(root / "attempts.json") == {key: 1, "B6__s1__scip": 1}
            assert all(p.read_bytes() == data for p, data in fingerprints.items())
        c.OUTPUT.mkdir(exist_ok=True, parents=True)
        c.save(c.OUTPUT / "controller_recovery_check.json",
               dict(scope="isolated synthetic workers using production supervisor",
                    interrupted_supervisor=True, same_worker_pid_after_resume=True,
                    completed_cells=2, resubmitted_verified_cells=0))
        print("Supervisor adopts the live PID and reuses both verified endpoints.")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--isolated":
        supervise(Path(sys.argv[2]).resolve())
    else:
        run()
