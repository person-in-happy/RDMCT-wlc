"""Run one reference with the unchanged long-budget dispatcher and original Model D."""
import argparse
from pathlib import Path
import subprocess
import sys
from adapter import HERE, KEY, OUT, SEEDS, configure, long, spec
import inputs


class ReferenceProcesses:
    def __getattr__(self,name):
        return getattr(subprocess,name)

    def Popen(self, args, **kwargs):
        args=list(args)
        i=args.index(str(long.HERE/"runner.py"))
        if args[i+1]!="worker":
            raise ValueError("Unexpected reference subprocess")
        args[i]=str(HERE/"reference_job.py")
        return subprocess.Popen(args,**kwargs)


def main():
    if len(sys.argv)>1 and sys.argv[1]=="worker":
        configure()
        return long.worker(Path(sys.argv[2]),sys.argv[3])
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seed",required=True,type=int,choices=SEEDS)
    ap.add_argument("--output",type=Path,default=OUT)
    a=ap.parse_args()
    inputs.case_spec=lambda key: spec(a.seed,"full")
    long.BUDGETS[KEY]=(3600,5400)
    long.subprocess=ReferenceProcesses()
    root=a.output.resolve()/"references"/f"s{a.seed}"
    return long.controller(root,[KEY],1)


if __name__=="__main__":
    raise SystemExit(main())
