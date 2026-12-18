# under-test: vcs_core._restore_protocol
"""Stop a direct core restore at a named transition in a new process."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from vcs_core import _restore_protocol as protocol
from vcs_core.store import Store


def _run() -> None:
    key, dest, name = sys.argv[1:]
    obj, field = {
        "intent": (protocol, "_stage"),
        "move": (protocol, "rename_exclusive"),
        "reserved": (protocol, "_publish"),
        "grant": (protocol, "render_restore"),
        "files": (protocol, "complete_workspace"),
        "checkpoint": (Store, "_advance_materialized_to"),
        "locator": (protocol, "publish_locator"),
        "cleanup": (protocol, "_finish"),
    }[name]

    def die(*args, **kwargs):
        os._exit(72)

    setattr(obj, field, die)
    protocol.restore_installation(key, Path(dest), retire_attempt=None, validate=lambda _: None)


if __name__ == "__main__":
    _run()
