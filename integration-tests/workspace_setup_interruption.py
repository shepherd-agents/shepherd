# under-test: vcs_core._installation
"""Stop one initializer at the named boundary in the shared setup protocol."""

from __future__ import annotations

import os
import sys

from vcs_core import _installation as install


def _run() -> None:
    point, program, *args = sys.argv[1:]
    if program == "shepherd":
        from shepherd.cli import main as command
    else:
        from vcs_core.cli import main as command

    def stop(*a, **kw):
        os._exit(78)

    if point == "intent":
        install.prepare_locator = stop
    elif point == "staged":
        install.publish_locator = stop
    elif point in {"visible", "synced"}:
        publish_locator = install.publish_locator

        def publish(location, identifier, *, staged):
            target = location.locator
            source = target.with_name(".claim-" + identifier)
            # Only interrupt the final, exclusive claim move. The prepared
            # sibling and private identity have already been synchronized.
            assert source.name.startswith(".claim-")
            sync = os.fsync

            def at_directory(fd):
                assert target.exists()
                assert not source.exists()
                assert os.path.samestat(os.fstat(fd), target.parent.stat())
                if point == "synced":
                    sync(fd)
                stop()

            os.fsync = at_directory
            publish_locator(location, identifier, staged=staged)

        install.publish_locator = publish
    elif point == "claimed":
        # Stop after the claim becomes durable and before store provisioning.
        update = install.Maintenance.update

        def after_claim(self, **fields):
            resolved = update(self, **fields)
            if fields.get("setup_phase") == "claimed":
                stop()
            return resolved

        install.Maintenance.update = after_claim
    elif point == "complete":
        complete = install.Setup.complete

        def lost_reply(*a, **kw):
            complete(*a, **kw)
            stop()

        install.Setup.complete = lost_reply
    else:
        raise AssertionError(point)
    command(["init", *args])


if __name__ == "__main__":
    _run()
