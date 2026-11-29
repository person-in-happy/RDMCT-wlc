"""Run the registered reference supervisor with Windows sharing-error retries."""
import argparse
from contextlib import ExitStack, contextmanager
from functools import wraps
from pathlib import Path
import time
from unittest.mock import patch

import warm_reference


def retry_sharing(function):
    @wraps(function)
    def call(*args, **kwargs):
        for delay in (.02, .04, .08, .16, .32, .5, None):
            try:
                return function(*args, **kwargs)
            except PermissionError:
                if delay is None:
                    raise
                time.sleep(delay)
    return call


@contextmanager
def file_retries(*modules):
    with ExitStack() as scope:
        for module in modules:
            for name in ("read","save"):
                original = getattr(module,name,None)
                if original is not None:
                    scope.enter_context(patch.object(module,name,retry_sharing(original)))
        yield


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--case", choices=warm_reference.KEYS, required=True)
    p.add_argument("--seed", type=int, choices=(1,2,3), required=True)
    p.add_argument("--output", type=Path, required=True)
    arg = p.parse_args()
    with file_retries(warm_reference, warm_reference.runner):
        raise SystemExit(warm_reference.run(arg.case, arg.seed, arg.output))
