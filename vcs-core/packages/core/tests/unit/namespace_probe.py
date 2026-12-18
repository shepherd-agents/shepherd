# under-test: vcs_core._host_locks
"""Report namespace contention from a process using a different home."""

from __future__ import annotations

import sys
from pathlib import Path

from vcs_core import _host_locks as locks


def _run() -> None:
    locks._NAMESPACE_WAIT = 0.2
    for name in sys.argv[1:]:
        try:
            with locks.namespace_lock(Path(name)):
                print("acquired")
        except locks.WorkspaceBusyError:
            print("busy")


if __name__ == "__main__":
    _run()
