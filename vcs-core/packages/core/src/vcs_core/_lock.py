"""Multi-coordinator exclusion via a filesystem lock.

Reclaim is **process-identity authoritative**, not time-based. A held lock is stolen
only when its holder is provably gone: the PID is dead, or the PID is alive but its
recorded process start time no longer matches the process now at that PID (the PID was
recycled by an unrelated process). A genuinely live holder is *never* reclaimed, however
long it has held the lock.

There is deliberately no age timeout. An age-based "stale lock" reclaim would steal the
lock of a run that simply takes longer than the timeout — and, with run-start
auto-recovery, the stealer would then archive that still-live run's operations. The
identity check makes the age timeout unnecessary: every dead-holder case (crash, kill,
power-loss, PID reuse) is reclaimed at once, and the one case that must not be reclaimed
— a live long run — is exactly the one the identity check protects.

A permanent guard inode serializes checking, claiming, reclaiming and releasing
the ownership record. Never unlink the guard: replacing its inode would permit
two independent flock holders. The guard is held only during ownership updates,
not for the session lifetime, and is released by the OS on process loss.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from vcs_core._errors import ActivationError
from vcs_core._host_locks import WorkspaceBusyError, publication_lock
from vcs_core._posix_primitives import process_identity, publish_bytes, read_owned_file

if TYPE_CHECKING:
    from collections.abc import Iterator

    from vcs_core.vcscore import VcsCore


class _LockHolder(NamedTuple):
    pid: int
    start_time: str | None  # None means the holder cannot be reclaimed by PID reuse.
    age: float


def claim_execution_session(owner: VcsCore) -> None:
    """Prove the current attachment immediately before taking runtime ownership."""
    from vcs_core._host_locks import installation_lock
    from vcs_core._installation import open_installation, verify_attachment
    from vcs_core._workspace_association import discover_workspace

    item = owner.store._installation
    if item is None:
        acquire_session_lock(owner._repo_path, owner._session_id)
        return
    with installation_lock(item.root):
        current = open_installation(item.workspace_id)
        if (
            current.root != item.root
            or item.attachment is None
            or current.record.active_attachment != item.record.active_attachment
            or current.record.pending_restore is not None
            or current.record.pending_disposal is not None
        ):
            raise ActivationError("Workspace is detached or has moved. Reopen it before activating.")
        try:
            location = discover_workspace(item.attachment.project)
            if location is None or verify_attachment(current, location).attachment != item.attachment:
                raise ActivationError("Workspace attachment changed. Reopen it before activating.")
        except (OSError, ValueError, RuntimeError) as exc:
            raise ActivationError("Cannot verify workspace attachment. Reopen it before activating.") from exc
        acquire_session_lock(owner._repo_path, owner._session_id)


def acquire_session_lock(repo_path: str, session_id: str) -> None:
    """Acquire the cross-process lock on the resolved repository.

    Uses a short exclusive guard and complete atomic claim. The record contains the session
    id, PID, timestamp, and (best-effort) process start time. A pre-existing lock is
    reclaimed only if its holder is provably gone (see the module docstring); otherwise
    activation fails closed rather than stealing a live session's lock.
    """
    with _session_lock_guard(repo_path, blocking=False):
        lock_path = Path(repo_path) / "session.lock"
        if lock_path.exists():
            holder = _read_lock(str(lock_path))
            if not _holder_is_gone(holder):
                raise ActivationError(
                    f"Repository locked by session (PID {holder.pid}, held {holder.age:.0f}s). "
                    "Another session is active or ownership is uncertain. Inspect it before retrying."
                )
            lock_path.unlink()
        _claim_lock(lock_path, session_id)


def release_session_lock(repo_path: str, session_id: str) -> None:
    """Release this session's lock if this session still owns it."""
    with _session_lock_guard(repo_path, blocking=True):
        lock = Path(repo_path) / "session.lock"
        with contextlib.suppress(FileNotFoundError):
            held_session_id = read_owned_file(lock, maximum=8192).decode().split("\n", 1)[0]
            if held_session_id == session_id:
                lock.unlink()


@contextlib.contextmanager
def _session_lock_guard(repo_path: str, *, blocking: bool) -> Iterator[None]:
    """Serialize ownership updates on one stable inode, including foreign release."""
    try:
        with publication_lock(Path(repo_path) / "session.lock.guard", blocking=blocking):
            yield
    except WorkspaceBusyError:
        raise ActivationError("Repository session ownership is being updated. Retry activation.") from None


def _claim_lock(path: Path, session_id: str) -> None:
    """Expose only complete ownership bytes; abandoned temporary files grant nothing."""
    publish_bytes(path, _lock_payload(session_id), exclusive=True)


def _lock_payload(session_id: str) -> bytes:
    """Serialize the lock as ``session_id / pid / timestamp / start_time`` (one per line).

    The start time is a trailing (optional) line, so a reader that only wants the pid /
    timestamp — and any legacy 3-line lock — parses unchanged.
    """
    start = _process_start_time(os.getpid()) or ""
    return f"{session_id}\n{os.getpid()}\n{time.time()}\n{start}\n".encode()


def _read_lock(lock_path: str) -> _LockHolder:
    """Read a lock file into a holder record (tolerant of the legacy 3-line format)."""
    try:
        lines = read_owned_file(Path(lock_path), maximum=8192).decode().strip().split("\n")
        if len(lines) not in (3, 4) or not lines[0] or not 0 < int(lines[1]) < 2**31:
            raise ValueError("invalid lock fields")
        pid = int(lines[1])
        age = time.time() - float(lines[2])
    except (OSError, ValueError) as exc:
        raise ActivationError("Cannot verify the existing session record. Preserve it and inspect ownership.") from exc
    start_time = lines[3] if len(lines) > 3 and lines[3] else None
    return _LockHolder(pid=pid, start_time=start_time, age=age)


def _holder_is_gone(holder: _LockHolder) -> bool:
    """Whether the lock's holder is provably no longer running.

    Dead PID -> gone. Live PID whose recorded start time no longer matches the process
    now at that PID -> the PID was recycled, so the original holder is gone. A live PID
    with a matching — or unverifiable — start time is treated as a live holder and never
    stolen.
    """
    if not _pid_alive(holder.pid):
        return True
    if holder.start_time is None or not re.fullmatch(
        r"(?:[0-9]+\.[0-9]{6}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9]+)",
        holder.start_time,
    ):
        return False  # Malformed or missing start evidence cannot authorize reclamation.
    current = _process_start_time(holder.pid)
    if current is None or (":" in current) != (":" in holder.start_time):
        return False  # cannot verify the identity now -> assume live
    return current != holder.start_time  # start-time mismatch -> PID reused -> holder gone


def _process_start_time(pid: int) -> str | None:
    """Best-effort, stable process creation-time string; ``None`` if unknowable."""
    identity = process_identity(pid)
    return identity.started if identity else None


def _pid_alive(pid: int) -> bool:
    """Check if a process is alive via ``kill(0)``."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Process exists but we can't signal it
    identity = process_identity(pid)
    return identity is None or not identity.zombie
