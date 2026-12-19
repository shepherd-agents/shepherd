# under-test: vcs_core._restore_protocol
"""Stop a Shepherd restore command at a durable transition."""

from __future__ import annotations

import os
import sys

from shepherd.cli import main as command
from vcs_core import _restore_protocol as protocol
from vcs_core.store import Store


def _run() -> None:
    point, *arguments = sys.argv[1:]
    owner, field = {
        "intent": (protocol, "_prepare"),
        "staged": (protocol, "rename_exclusive"),
        "moved": (protocol, "rename_exclusive"),
        "reserved": (protocol, "_publish"),
        "files": (protocol, "render_restore"),
        "checkpoint": (Store, "_advance_materialized_to"),
        "locator": (protocol, "publish_locator"),
        "terminal": (protocol, "_finish"),
        "cleanup": (protocol, "clear_materialization_run"),
    }[point]
    original = getattr(owner, field)

    def die(*args, **kwargs):
        if point in {"moved", "locator"}:
            original(*args, **kwargs)
        os._exit(78)

    setattr(owner, field, die)
    command(arguments)


if __name__ == "__main__":
    _run()
