"""Exercise controller interruption, PID adoption and completed-cell reuse outside the production campaign."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from campaign import OUTPUT, SCRIPT, check, save


def wait_for(predicate, seconds=35):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        value = predicate()
        if value:
            return value
        time.sleep(.07)
    raise TimeoutError("Recovery smoke check timed out.")


def json_if_exists(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="table3-recovery-") as temp:
        root = Path(temp)
        fake = root / "standin.py"
        fake.write_text("import sys,time\nfrom pathlib import Path\np=Path(sys.argv[-1]);p.mkdir()\n"
                        "(p/'started').write_text(str(time.time()))\ntime.sleep(1.8)\n(p/'done').write_text(str(time.time()))\n")
        controller = root / "supervise.py"
        controller.write_text(
            "import sys,time\nfrom pathlib import Path\n"
            f"sys.path.insert(0,{str(SCRIPT.parent)!r})\nimport campaign as c\n"
            f"c.OUTPUT=Path({str(root / 'run')!r});c.SCRIPT=Path({str(fake)!r})\n"
            "c.SEEDS={'B3': (0,10,18)};c.METHODS=('scip',)\n"
            "c.usable=lambda case,seed,method: next((r for r in c.candidates(case,seed,method) if (r/'done').is_file()),None)\n"
            "original_sleep=time.sleep;c.time.sleep=lambda seconds:original_sleep(.12)\nc.supervise()\n")
        def launch():
            return subprocess.Popen([sys.executable, str(controller)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        work = root / "run"
        runs = work / "attempts" / "B3__s1__scip"
        proc = launch()
        wait_for(lambda: (runs / "001" / "started").exists())
        initial_pid = json_if_exists(work / "processes.json")["B3__s1__scip"]["pid"]
        proc.terminate()
        proc.wait(timeout=8)
        resumed = launch()
        wait_for(lambda: (runs / "001" / "done").exists())
        check(resumed.wait(timeout=35) == 0, "Restarted supervisor failed")
        check((work / "status.json").is_file() and json_if_exists(work / "status.json")["completed"] == 3, "Completion")
        same_pid = json_if_exists(work / "processes.json")["B3__s1__scip"]["pid"]
        check(initial_pid == same_pid and not (runs / "002").exists(), "Lost or duplicated live worker")
        completed_bytes = [(p, p.read_bytes()) for p in work.rglob("done")]
        check(launch().wait(timeout=35) == 0, "Completed campaign restart failed")
        check(all(p.read_bytes() == contents for p, contents in completed_bytes), "Completed cell was rewritten")
        save(OUTPUT / "recovery_check.json", dict(scope="Isolated simulated workers, actual supervisor code and OS processes",
             supervisor_interrupted=True, worker_pid_adopted=True, duplicate_attempts=0, completed_cells_reused=len(completed_bytes)))
