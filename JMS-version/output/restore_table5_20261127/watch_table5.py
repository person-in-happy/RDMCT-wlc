"""Apply the user's 12-hour cap to the currently attached Table 5 controller."""
from datetime import datetime
import json
from pathlib import Path
import sys
import time

import psutil

HERE = Path(__file__).resolve().parent
JMS = HERE.parents[1]
OUT = JMS / "results/table5_original_matched_20261127"
ENTRY = JMS / "experiments/table5_original_matched_20261127/run.py"
LIMIT = 12 * 3600


def over_budget(state, now):
    updated = datetime.fromisoformat(state["updated"]).timestamp()
    elapsed = state["elapsed_seconds"] + max(0, now - updated)
    return max(elapsed, state["estimated_total_seconds"]) > LIMIT


def log(message):
    with (HERE / "table5_budget.log").open("a", encoding="utf-8") as stream:
        print(datetime.now().astimezone().isoformat(timespec="seconds"), message, file=stream)


def watch(pid):
    controller = psutil.Process(pid)
    command = controller.cmdline()
    if command[-1] != "run" or Path(command[-2]).resolve() != ENTRY:
        raise ValueError("Unexpected controller command")
    requested = False
    log(f"Watching controller {pid}, created {controller.create_time()}, limit {LIMIT} s")
    while controller.is_running():
        try:
            state = json.loads((OUT / "status.json").read_bytes())
        except (OSError, ValueError):
            time.sleep(2)
            continue
        if state["mode"] != "running":
            log(f"Controller state: {state['mode']}")
            return
        if not requested and over_budget(state, time.time()) and controller.is_running():
            (OUT / "pause.request").touch()
            requested = True
            log(f"Checkpoint pause requested. Controller snapshot: {state}")
        time.sleep(10)
    log("Attached controller exited")


if __name__ == "__main__":
    watch(int(sys.argv[1]))
