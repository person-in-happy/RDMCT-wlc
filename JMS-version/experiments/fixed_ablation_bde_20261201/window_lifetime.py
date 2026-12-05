"""Release each SCIP window after its receipts have been copied."""
import gc
import weakref
from contextlib import contextmanager
from unittest.mock import patch

import large_primary


class ManagedWindow(large_primary.ScipWindow):
    def _optimize(self, model, *args):
        # solve() owns the strong reference until freeProb(). The cut plug-in
        # and event handler remain registered with SCIP until model destruction.
        # They must not keep that sole owner alive between windows.
        return super()._optimize(weakref.proxy(model), *args)

    def solve(self, *args, **kwargs):
        result = super().solve(*args, **kwargs)
        gc.collect()
        return result


@contextmanager
def managed_windows():
    with patch.object(large_primary, "ScipWindow", ManagedWindow):
        yield
