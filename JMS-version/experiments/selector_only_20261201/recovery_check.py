"""Isolated two-attempt test of the native checkpoint and cumulative-budget recovery."""
import subprocess
import sys
import time

from run import HERE, OUT, prepare, prepare_all


def run():
    case, seed = "n2_h3", 1
    output = OUT/"recovery_smoke"
    proof = output/"recovery_check.json"
    if proof.exists() and prepare.read(proof)["passed"]:
        return
    prepare_all(output,[(case,seed)])
    root = output/"references"/f"{case}__s{seed}"
    folder = root/case
    snapshots = []
    for trial in (1,2):
        cmd = [sys.executable,"-B","-u",str(HERE/"selector_worker.py"),"--case",case,"--seed","1","--output",str(output)]
        with (output/f"test-{trial}.log").open("ab") as log:
            process = subprocess.Popen(cmd,stdout=log,stderr=log)
        while process.poll() is None:
            if (folder/"case.json").exists():
                state=prepare.read(folder/"case.json")
                a=state["active"]
                if a:
                    att=folder/"attempts"/a["token"]
                    if (att/"latest.json").exists() and (trial==1 or a["token"]!=snapshots[0]["attempt"]):
                        (root/"pause.request").touch()
                        break
            time.sleep(.1)
        if process.wait(timeout=40)!=130:
            raise RuntimeError(f"Expected a clean pause in attempt {trial}")
        state=prepare.read(folder/"case.json")
        plan=prepare.read(att/"plan.json")
        if state["state"]!="queued" or state["active"] or not state["recovery_endpoint"]:
            raise ValueError("Pause lost the verified recovery endpoint")
        snapshots.append(dict(attempt=a["token"], elapsed=state["elapsed_seconds"], source=plan["source"],
                              prior=plan["prior"], recovery=state["recovery_endpoint"]))
    first,second=snapshots
    assert second["prior"]==first["elapsed"] and second["source"]==first["recovery"]
    assert second["elapsed"]>first["elapsed"]
    prepare.store(proof,dict(passed=True, case=case, seed=seed, attempts=snapshots,
                             recovery="Validated schedule/assignment, phase and charged time; native tree is rebuilt."))
    print("Recovery passed. Original witness and cumulative clock were used by attempt two.",flush=True)


if __name__=="__main__":
    run()
