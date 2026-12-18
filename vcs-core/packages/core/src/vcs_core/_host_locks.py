"""Cooperative host ownership for workspace setup, inspection and physical work."""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import threading
import time
from contextlib import ExitStack, contextmanager
from enum import IntEnum
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._patch_manager import trusted_host_file_io
from vcs_core._posix_primitives import canonical_directory, directory_fd, directory_info, private_directory
from vcs_core._regular_file import alias_key

if TYPE_CHECKING:
    from collections.abc import Iterator


class LockRank(IntEnum):
    """Acquisition order. A shared ancestor and its target form one namespace lock."""

    NAMESPACE = 10
    INSTALLATION = 20
    WORKTREE = 30
    PUBLICATION = 40


class WorkspaceBusyError(InvalidRepositoryStateError):
    """Another process holds a required lock or the lock namespace is unstable."""


_local = threading.local()
_BUCKETS = 4096
_SHALLOW_BUCKETS = 128
_NAMESPACE_WAIT = 5.0


def _held() -> tuple[tuple[LockRank, Path, bool], ...]:
    if getattr(_local, "pid", None) != os.getpid():
        _local.pid, _local.held = os.getpid(), ()
    return tuple(_local.held)


def holds_lock(rank: LockRank, path: Path, *, exclusive: bool = True) -> bool:
    """Check ownership in the calling thread, excluding records inherited across fork."""
    return any(r == rank and p == path and not (exclusive and shared) for r, p, shared in _held())


@contextmanager
def _ranked(rank: LockRank, path: Path, *, shared: bool = False) -> Iterator[bool]:
    held = _held()
    if holds_lock(rank, path, exclusive=not shared):
        yield False
        return
    # A detached predecessor may need to verify a different installation at
    # the old path. Reads use LOCK_NB, so a peer's exclusive claim fails closed.
    peer_read = shared and rank == LockRank.INSTALLATION and not any(p == path for _, p, _ in held)
    if held and (held[-1][0] > rank or (held[-1][0] == rank and not peer_read)):
        raise InvalidRepositoryStateError(f"workspace lock order violation: {held[-1][0].name} then {rank.name}")
    _local.held = (*held, (rank, path, shared))
    try:
        yield True
    finally:
        _local.held = held


def _flock(fd: int, path: Path, *, shared: bool, blocking: bool = False) -> None:
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        raise WorkspaceBusyError(f"workspace busy at {path}, retry after the current operation") from None


@contextmanager
def _lock_file(path: Path, *, shared: bool = False, blocking: bool = False) -> Iterator[int]:
    with trusted_host_file_io(), directory_fd(path.parent) as parent:
        fd = os.open(
            path.name,
            os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=parent,
        )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise PermissionError(f"unsafe lock file at {path}")
        _flock(fd, path, shared=shared, blocking=blocking)
        if not os.path.samestat(info, path.lstat()):
            raise FileNotFoundError(f"workspace lock was replaced during acquisition: {path}")
        yield fd
    finally:
        os.close(fd)


def _namespace_root() -> Path:
    # The rendezvous path may not depend on any caller-controlled environment.
    return Path("/tmp").resolve(strict=True) / f"vcs-core-names-{os.getuid()}"


def _namespace_key(project: Path) -> Path:
    # Use the verified parent and conservative folding for an uncreated restore name.
    try:
        return canonical_directory(project)
    except (FileNotFoundError, NotADirectoryError):
        return canonical_directory(project.parent) / project.name


def _buckets(project: Path) -> dict[int, bool]:
    # Each value denotes a shared lock. The target always overrides a collision.
    shared: dict[int, bool] = {}
    for path in (*reversed(project.parents), project):
        key = os.fsencode(alias_key(str(path)))
        digest = int.from_bytes(hashlib.sha256(key).digest()[:4], "big")
        # A target colliding with / or /tmp would otherwise serialize unrelated
        # setups host-wide. Reserve a separate range for common shallow roots.
        if len(path.parts) <= 3:
            bucket = digest % _SHALLOW_BUCKETS
        else:
            bucket = _SHALLOW_BUCKETS + digest % (_BUCKETS - _SHALLOW_BUCKETS)
        shared[bucket] = path != project
    return shared


def _acquire_namespace(stack: ExitStack, project: Path) -> None:
    root = _namespace_root()
    with trusted_host_file_io():
        private_directory(root)
    original = directory_info(root, private=True)
    acquired: dict[Path, int] = {}
    for bucket, shared in sorted(_buckets(project).items()):
        path = root / f"{bucket:04d}.lock"
        acquired[path] = stack.enter_context(_lock_file(path, shared=shared))
    if not os.path.samestat(original, directory_info(root, private=True)) or any(
        not os.path.samestat(path.lstat(), os.fstat(fd)) for path, fd in acquired.items()
    ):
        raise FileNotFoundError("workspace namespace changed during acquisition")


@contextmanager
def namespace_lock(project: Path) -> Iterator[None]:
    """Exclude parent/child setup and restore through a bounded per-user bucket table."""
    key = _namespace_key(project)
    with _ranked(LockRank.NAMESPACE, key) as first:
        if not first:
            yield
            return
        deadline = time.monotonic() + _NAMESPACE_WAIT
        delay = 0.01
        changes = 0
        while True:
            with ExitStack() as stack:
                try:
                    _acquire_namespace(stack, key)
                except FileNotFoundError as exc:
                    changes += 1
                    if changes >= 5:
                        raise WorkspaceBusyError(
                            f"workspace namespace changed at {key}, check the lock directory"
                        ) from exc
                except WorkspaceBusyError as exc:
                    if time.monotonic() >= deadline:
                        raise WorkspaceBusyError(
                            f"workspace namespace busy at {key}, retry after concurrent setup or restore completes"
                        ) from exc
                else:
                    yield
                    return
            # Never wait with even a shared bucket held. A hash collision with
            # an unrelated active setup is normal and should clear quickly.
            time.sleep(delay)
            delay = min(0.1, 2 * delay)


@contextmanager
def installation_lock(root: Path, *, shared: bool = False) -> Iterator[None]:
    """Lock the stable installation directory itself, requiring no writes for readers."""
    with _ranked(LockRank.INSTALLATION, root, shared=shared) as first:
        if not first:
            yield
            return
        directory_info(root, private=True)
        with directory_fd(root) as fd:
            _flock(fd, root, shared=shared)
            if not os.path.samestat(os.fstat(fd), directory_info(root, private=True)):
                raise WorkspaceBusyError(f"workspace installation changed at {root}")
            yield


@contextmanager
def worktree_lock(git_dir: Path) -> Iterator[None]:
    """Serialize checkout writes across prefixes and private homes."""
    with _ranked(LockRank.WORKTREE, git_dir) as first:
        if not first:
            yield
            return
        admin = directory_info(git_dir)
        control = git_dir / "vcs-core"
        with trusted_host_file_io():
            private_directory(control)
        before = directory_info(control, private=True)
        with _lock_file(control / "worktree.lock"):
            if not os.path.samestat(admin, git_dir.lstat()) or not os.path.samestat(before, control.lstat()):
                raise WorkspaceBusyError("worktree administration changed during lock acquisition")
            yield


@contextmanager
def publication_lock(path: Path, *, blocking: bool = False) -> Iterator[None]:
    """Acquire one permanent, verified publication guard at the final rank."""
    with _ranked(LockRank.PUBLICATION, path) as first:
        if not first:
            yield
            return
        with _lock_file(path, blocking=blocking):
            yield
