"""Guarded trace database admission with one header descriptor per inode.

On POSIX closing any independent descriptor can release every SQLite byte
range lock this process holds on that inode. Only the last client closes it.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator

Mode = Literal["reader", "writer", "rollback"]


class TraceAccessError(RuntimeError):
    """The requested snapshot cannot be established without side effects."""


@dataclass
class _Pin:
    fd: int
    clients: int = 0
    additional: list[int] = field(default_factory=list)
    maintenance: bool = False


_guard = threading.RLock()
_pins: dict[tuple[int, int], _Pin] = {}


def _identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise TraceAccessError(f"Unsafe trace database at {path}")
    return info.st_dev, info.st_ino


def _validate_header(path: Path, pin: _Pin, *, fresh: bool) -> None:
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm")):
        raise TraceAccessError("Unexpected WAL sidecars. Preserve the database for inspection.")
    journal = Path(str(path) + "-journal")
    if os.path.lexists(journal):
        _identity(journal)
    header = os.pread(pin.fd, 100, 0)
    if not header and fresh:
        return
    if len(header) != 100 or not header.startswith(b"SQLite format 3\0"):
        raise TraceAccessError("Invalid or truncated trace database header.")
    if header[18:20] != b"\x01\x01":
        raise TraceAccessError("WAL or unsupported trace database format. Preserve the database.")


@contextmanager
def _header(path: Path, mode: Mode) -> Iterator[tuple[_Pin, bool]]:
    with _guard:
        fresh = False
        try:
            key = _identity(path)
        except FileNotFoundError:
            if mode != "writer":
                raise
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            info = os.fstat(fd)
            key = info.st_dev, info.st_ino
            _pins[key] = _Pin(fd)
            fresh = True
        if key not in _pins:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(fd)
            actual = info.st_dev, info.st_ino
            if actual != key:
                # A changed name must never be used to authorize a different database.
                if actual in _pins:
                    _pins[actual].additional.append(fd)
                else:
                    os.close(fd)
                raise TraceAccessError("Trace database changed while pinning.")
            _pins[key] = _Pin(fd)
        pin = _pins[key]
        if pin.maintenance or (mode == "rollback" and pin.clients):
            raise TraceAccessError("Trace database has live clients. Close them before maintenance.")
        if not pin.clients:
            pin.maintenance = mode == "rollback"
        # Installation ownership excludes cooperating replacement and mode
        # changes. Never flock the database itself: on Darwin this can
        # conflict with SQLite's own byte-range locks in this process.
        pin.clients += 1
    try:
        with _guard:
            if _identity(path) != key:
                raise TraceAccessError("Trace database changed before admission.")
            _validate_header(path, pin, fresh=fresh)
        yield pin, fresh
    finally:
        with _guard:
            pin.clients -= 1
            if not pin.clients:
                del _pins[key]
                for fd in (pin.fd, *pin.additional):
                    os.close(fd)


def _snapshot(db: sqlite3.Connection) -> None:
    db.execute("BEGIN")
    with closing(db.execute("SELECT value FROM meta WHERE key='next_commit_seq'")) as cursor:
        if cursor.fetchone() is None:
            raise TraceAccessError("Trace database lacks committed sequence metadata.")


def _reason(exc: sqlite3.Error) -> str:
    code = getattr(exc, "sqlite_errorcode", None)
    if code == sqlite3.SQLITE_BUSY:
        return "Trace database busy. Wait for the writer to finish."
    if code == sqlite3.SQLITE_READONLY_ROLLBACK:
        return "Trace database requires explicit rollback recovery."
    return f"Trace database unavailable ({code}): {exc}"


@contextmanager
def connection(path: str, mode: Mode) -> Iterator[sqlite3.Connection]:
    if path == ":memory:" and mode == "writer":
        with closing(sqlite3.connect(path, isolation_level=None, check_same_thread=False)) as db:
            yield db
        return
    target = Path(path).absolute()
    with _header(target, mode) as (pin, fresh):
        uri = target.as_uri()
        try:
            with _guard:
                if not os.path.samestat(target.lstat(), os.fstat(pin.fd)):
                    raise TraceAccessError("Trace path changed before open.")
                _validate_header(target, pin, fresh=fresh)
                if mode == "writer" and not fresh:
                    # A normal writer must never perform implicit recovery on open.
                    with closing(sqlite3.connect(uri + "?mode=ro", uri=True, timeout=0)) as check:
                        _snapshot(check)
                        check.rollback()
                db = sqlite3.connect(
                    uri + ("?mode=ro" if mode == "reader" else "?mode=rw"),
                    uri=True,
                    isolation_level=None,
                    timeout=0,
                    check_same_thread=False,
                )
        except sqlite3.Error as exc:
            raise TraceAccessError(_reason(exc)) from exc
        try:
            with _guard:
                if not os.path.samestat(target.lstat(), os.fstat(pin.fd)):
                    raise TraceAccessError("Trace path changed during open.")
                _validate_header(target, pin, fresh=fresh)
                if mode != "writer":
                    try:
                        _snapshot(db)
                    except sqlite3.Error as exc:
                        raise TraceAccessError(_reason(exc)) from exc
            yield db
        finally:
            try:
                if db.in_transaction:
                    db.rollback()
            finally:
                db.close()
