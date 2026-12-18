"""Small trusted supervisor journal helpers; never consume worker-supplied paths."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator


def private_root(root: Path) -> Path:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077 or root.stat().st_uid != os.getuid():
        raise ValueError("preparation control root must be a private owned directory")
    return root.resolve()


def context_identity(root: Path) -> str:
    """Issue/reopen one durable context; never adopt old or relocated control state."""
    root = private_root(root)
    path = root / "context.json"
    if not path.exists():
        with control_lock(root) as _locked:
            if not path.exists():
                if any(entry.name != "control.lock" for entry in root.iterdir()):
                    raise ValueError("unscoped preparation state requires a fresh control root")
                claim_record(
                    path, {"schema": "vcs_core.preparation_context.v1", "id": uuid.uuid4().hex, "root": str(root)}
                )
    # Published context bytes are immutable. Reopen/cleanup must not wait for an
    # unrelated issuer holding the initialization lock after publication.
    return existing_context_identity(root)


def existing_context_identity(root: Path) -> str:
    """Check a published identity without provisioning a new owner or any control files."""
    from vcs_core._posix_primitives import directory_info, read_owned_file

    directory_info(root, private=True)
    value = json.loads(read_owned_file(root / "context.json", maximum=1_048_576))
    if type(value) is not dict:
        raise ValueError("invalid preparation control record")
    identity = value.get("id")
    if (
        set(value) != {"schema", "id", "root"}
        or value["schema"] != "vcs_core.preparation_context.v1"
        or value["root"] != str(root)
        or type(identity) is not str
        or len(identity) != 32
        or any(char not in "0123456789abcdef" for char in identity)
    ):
        raise ValueError("invalid or relocated preparation context")
    return identity


def write_record(path: Path, value: dict[str, Any]) -> None:
    """Publish a complete durable record; owned directories are never worker-readable."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_record(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("oversized preparation control record")
    result = json.loads(raw)
    if type(result) is not dict:
        raise ValueError("invalid preparation control record")
    return result


def claim_record(path: Path, value: dict[str, Any]) -> bool:
    """Publish complete bytes once without replacing a concurrent claimant.

    The private temporary file is never a claim. A crash before link leaves only
    unselected staging; after link, replay must preserve the claim even if its
    owner has not yet written a receipt. Temporary remnants confer no authority.
    """
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    fd, temporary = tempfile.mkstemp(prefix=".claim-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if read_record(path) != value:
                raise ValueError("preparation attempt identity reused for a different request") from None
            return False
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True
    finally:
        Path(temporary).unlink()


@contextmanager
def control_lock(directory: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Order cancellation against terminal receipt sealing across processes."""
    import fcntl

    with (directory / "control.lock").open("a+b") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def request_cancel(directory: Path) -> None:
    # A stalled sealer cannot make the caller's deadline wait on a journal lock.
    # The caller retries while waiting; a sealer already holding the lock has
    # won the terminal ordering, and checks owner loss before writing its receipt.
    with control_lock(directory, blocking=False) as acquired:
        if acquired and not (directory / "result.json").exists():
            write_record(directory / "cancel.json", {"cancelled": True})
