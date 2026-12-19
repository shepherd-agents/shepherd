"""Single-idle-render retention for private managed workspaces."""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import stat
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._posix_primitives import contains_mount, directory_fd, directory_info, publish_bytes, read_owned_file
from vcs_core._workspace_association import PhysicalIdentity

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core._installation import ResolvedInstallation


class SnapshotPin:
    """A lock on the rendered directory lasts as long as its carrier uses it."""

    def __init__(self, root: Path) -> None:
        self.fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            if not os.path.samestat(os.fstat(self.fd), root.lstat()):
                raise InvalidRepositoryStateError("Snapshot changed while being pinned.")
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        if getattr(self, "fd", -1) >= 0:
            os.close(self.fd)
            self.fd = -1

    def __del__(self) -> None:
        self.close()


def _identity(item: ResolvedInstallation, root: Path, tree_oid: str) -> dict[str, object]:
    return {
        "workspace_id": item.workspace_id,
        "setup_id": item.record.operation_id,
        "tree_oid": tree_oid,
        "directory": PhysicalIdentity.observe(root).model_dump(),
    }


def record_snapshot(item: ResolvedInstallation, directory: Path, tree_oid: str) -> None:
    """Bind the private temporary before rendering any file into it."""
    publish_bytes(
        directory / "owner.json",
        json.dumps(_identity(item, directory, tree_oid), sort_keys=True).encode(),
        exclusive=True,
    )


def _verify_owned(item: ResolvedInstallation, directory: Path) -> None:
    directory_info(directory)
    match = re.fullmatch(r"([a-f0-9]{40})|\.tmp-([a-f0-9]{40})-[a-f0-9]{32}", directory.name)
    if (
        match is None
        or contains_mount(directory)
        or _foreign_entry(directory)
        or {child.name for child in directory.iterdir()} - {"owner.json", "metadata.json", "root"}
    ):
        raise InvalidRepositoryStateError("Unverified workspace render. Preserve the cache entry for inspection.")
    try:
        raw = read_owned_file(directory / "owner.json", maximum=4096)
        owner = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise InvalidRepositoryStateError("Cannot verify workspace render ownership.") from exc
    if owner != _identity(item, directory, match[1] or match[2]):
        raise InvalidRepositoryStateError("Unverified workspace render. Preserve the cache entry for inspection.")


def require_idle_renders(item: ResolvedInstallation) -> None:
    """Under exclusive installation ownership, prove all render pins are gone."""
    snapshots = item.store_path / "runtime" / "snapshots"
    try:
        directory_info(snapshots.parent)
        directory_info(snapshots)
    except FileNotFoundError:
        return
    for path in snapshots.iterdir():
        with directory_fd(path) as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise InvalidRepositoryStateError("Close active workspace renders before disposal.") from exc
            _verify_owned(item, path)


def _prune(item: ResolvedInstallation, current: Path) -> None:
    # Recovery and journal ownership can outlive a process. Preserve their
    # physical inputs until a subsequent clean activation.
    if any((item.store_path / name).exists() for name in ("dirty", "materialization-run.json", "lifecycle-run.json")):
        return
    for directory in current.parent.iterdir():
        if directory == current:
            continue
        try:
            with directory_fd(directory) as fd:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                _verify_owned(item, directory)
                if not os.path.samestat(os.fstat(fd), directory.lstat()):
                    continue
                if not shutil.rmtree.avoids_symlink_attacks:
                    continue
                shutil.rmtree(directory)
        except (OSError, ValueError, InvalidRepositoryStateError):
            # Unknown ownership or a live reader must not invalidate a new render.
            continue


def _walk_error(error: OSError) -> None:
    raise error


def _foreign_entry(directory: Path) -> bool:
    device = directory.lstat().st_dev
    for _root, directories, files, fd in os.fwalk(directory, onerror=_walk_error, follow_symlinks=False):
        for name in (*directories, *files):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (
                info.st_dev != device
                or info.st_uid != os.getuid()
                or (not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
            ):
                return True
    return False


def pin_snapshot(item: ResolvedInstallation, directory: Path, tree_oid: str) -> SnapshotPin:
    """Only the store's private render cache participates in eviction."""
    if directory != item.store_path / "runtime" / "snapshots" / tree_oid:
        raise InvalidRepositoryStateError("Workspace snapshot path is outside the private cache.")
    pin = SnapshotPin(directory)
    try:
        _verify_owned(item, directory)
        _prune(item, directory)
    except BaseException:
        pin.close()
        raise
    return pin
