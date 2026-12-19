"""Installation publication exclusion, including surviving trusted Git writers.

The permanent inode is provisioned only with a new installation. Ownership is
thread-local and reentrant across manager instances; a fork cannot borrow it.
Close the descriptor to release: LOCK_UN would release a surviving child's lock.
"""

from __future__ import annotations

import os
import stat
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Concatenate, ParamSpec, Protocol, TypeVar

from vcs_core._errors import InvalidRepositoryStateError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

GUARD_NAME = "publication.guard"


@dataclass
class _Held:
    fd: int
    pid: int


class _OwnershipState(threading.local):
    def __init__(self) -> None:
        self.held: dict[tuple[int, int], _Held] = {}


_state = _OwnershipState()


def provision_publication_ownership(root: Path) -> None:
    """Create the permanent inode once, before publishing installation identity."""
    fd = os.open(root / GUARD_NAME, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0o600)
    os.close(fd)


def _open_guard(root: Path) -> int:
    try:
        fd = os.open(root / GUARD_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise InvalidRepositoryStateError(
            "publication ownership inode unavailable; preserve installation for repair"
        ) from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise InvalidRepositoryStateError("publication ownership inode must be a regular file")
    return fd


def validate_publication_ownership(root: Path) -> None:
    """Read-only validation; never recreate a missing ownership inode."""
    os.close(_open_guard(root))


class PublicationOwnership:
    """Bounded cooperative exclusion for one installation's publication owners."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @contextmanager
    def hold(self) -> Iterator[None]:
        import fcntl

        fd = _open_guard(self._root)
        info = os.fstat(fd)
        key = (info.st_dev, info.st_ino)
        prior = _state.held.get(key)
        if prior is not None:
            os.close(fd)
            if prior.pid != os.getpid():
                raise InvalidRepositoryStateError("forked process cannot borrow publication ownership")
            yield
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise InvalidRepositoryStateError(
                    "publication writer is active; retry after ownership is released"
                ) from exc
            try:
                _state.held[key] = _Held(fd, os.getpid())
                yield
            finally:
                _state.held.pop(key, None)
        finally:
            os.close(fd)


def publication_writer_fds() -> tuple[int, ...]:
    """Only trusted Git children inherit current-thread publication ownership."""
    if any(item.pid != os.getpid() for item in _state.held.values()):
        raise InvalidRepositoryStateError("forked process cannot inherit borrowed publication ownership")
    return tuple(item.fd for item in _state.held.values())


class _Participant(Protocol):
    _publication_ownership: PublicationOwnership


_P = ParamSpec("_P")
_R = TypeVar("_R")
_S = TypeVar("_S", bound=_Participant)


def publication_owned(function: Callable[Concatenate[_S, _P], _R]) -> Callable[Concatenate[_S, _P], _R]:
    """Keep one complete participating operation inside its ownership interval."""

    @wraps(function)
    def owned(participant: _S, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        with participant._publication_ownership.hold():
            return function(participant, *args, **kwargs)

    return owned
