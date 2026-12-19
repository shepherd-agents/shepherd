"""Release an owned runtime lock without replacing a caught interruption."""

from __future__ import annotations

import errno
import fcntl
import json
import os


class RuntimeLockCleanup:
    """Exact live descriptor owner retained only while release remains incomplete."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.owner = os.getpid()
        self.closed = False

    def close(self) -> None:
        """Confirm absence, refusing blind retry after an ambiguous close receipt.

        A descriptor number and inode cannot distinguish another open of the same
        lock. Once close raises, an open descriptor is therefore not safe to close
        again, even when its inode matches. Preserve it for explicit inspection.
        """
        if self.closed:
            return
        if os.getpid() != self.owner:
            raise RuntimeError("runtime lock cleanup belongs to its acquiring process")
        try:
            os.fstat(self.fd)
        except OSError as exc:
            if exc.errno != errno.EBADF:
                raise
            self.closed = True
            return
        raise RuntimeError("runtime lock close receipt is ambiguous; refuse descriptor retry")

    def release(self, primary: BaseException | None) -> None:
        """Attempt both unlock and close, retaining any failed release on the interruption."""
        if self.closed:
            return
        errors: list[tuple[str, BaseException]] = []
        if os.getpid() == self.owner:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except BaseException as exc:  # noqa: BLE001 - release must continue through cleanup interruption.
                errors.append(("runtime_lease_unlock", exc))
        try:
            os.close(self.fd)
        except BaseException as exc:  # noqa: BLE001 - preserve the primary interruption and its live owner.
            errors.append(("runtime_lease_close", exc))
            try:
                os.fstat(self.fd)
            except BaseException as observed:  # noqa: BLE001 - observation cannot replace the first interruption.
                if isinstance(observed, OSError) and observed.errno == errno.EBADF:
                    self.closed = True
                else:
                    errors.append(("runtime_lease_close_observation", observed))
        else:
            self.closed = True
        if not errors:
            return
        interruption = (
            primary
            if isinstance(primary, (KeyboardInterrupt, SystemExit))
            else next((exc for _, exc in errors if isinstance(exc, (KeyboardInterrupt, SystemExit))), None)
        )
        if interruption is None:
            raise errors[0][1]
        secondary = [{"phase": phase, "type": type(exc).__name__, "message": str(exc)} for phase, exc in errors]
        if primary is not None and primary is not interruption:
            secondary.insert(
                0, {"phase": "runtime_lease_body", "type": type(primary).__name__, "message": str(primary)}
            )
        diagnostic = {"state": "released" if self.closed else "cleanup_pending", "secondary_errors": secondary}
        interruption.__dict__["_vcscore_runtime_lease_cleanup"] = diagnostic
        if not self.closed:
            interruption.__dict__["_vcscore_interrupted_runtime_lease"] = self
        interruption.add_note("vcs-core runtime lease cleanup: " + json.dumps(diagnostic, sort_keys=True))
        if interruption is not primary:
            raise interruption from primary
