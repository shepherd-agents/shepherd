"""Verified, template-free Git administration for a fresh restore."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from vcs_core._posix_primitives import contains_mount, read_owned_file, sync_directory
from vcs_core._workspace_association import InstallationError, PhysicalIdentity

_DIRECTORIES = {"objects", "objects/info", "objects/pack", "refs", "refs/heads", "refs/tags"}
_CONTROL = "vcs-core"
_MARKER = "vcs-core/pending-restore"
_LOCK = "vcs-core/worktree.lock"
_PROJECTS = "vcs-core/projects"
_LOCATOR = _PROJECTS + "/" + hashlib.sha256(b"").hexdigest()


def check_destination_parent(destination: Path) -> None:
    from vcs_core._installation import check_project
    from vcs_core._workspace_association import discover_workspace

    check_project(destination)
    if discover_workspace(destination.parent) is not None:
        raise InstallationError("Choose a destination outside other Git worktrees.")
    for parent in destination.parents:
        try:
            (parent / ".vcscore").lstat()
        except FileNotFoundError:
            continue
        raise InstallationError("Choose a destination outside existing standalone projects.")


def _inventory(root: Path) -> dict[str, str]:
    """Fingerprint a small, bounded tree. Never follow links or cross mount points."""
    if contains_mount(root):
        raise InstallationError("Cannot verify mounted restore administration.")
    result: dict[str, str] = {}
    pending = [root]
    while pending:
        path = pending.pop()
        info = path.lstat()
        if info.st_uid != os.getuid() or info.st_dev != root.lstat().st_dev or len(result) >= 32:
            raise InstallationError("Unexpected restore administration owner, mount or contents.")
        digest = hashlib.sha256(PhysicalIdentity.observe(path).model_dump_json().encode())
        if stat.S_ISDIR(info.st_mode):
            for entry in path.iterdir():
                if len(pending) >= 32:
                    raise InstallationError("Unexpected restore administration contents.")
                pending.append(entry)
        else:
            digest.update(read_owned_file(path, maximum=4096))
        result[str(path.relative_to(root))] = digest.hexdigest()
    return result


def fresh_git(root: Path, workspace_id: str, *, staged: bool = False) -> dict[str, str]:
    """Require an unborn main, no index, no refs, no objects, no hooks or exclude files."""
    git = root / ".git"
    entries = _inventory(git)
    required = {".", "config", "HEAD", *_DIRECTORIES}
    allowed = required | {_CONTROL, _MARKER}
    if not staged:
        allowed.update({_LOCK, _PROJECTS, _LOCATOR, _PROJECTS + "/.claim-" + workspace_id})
    if not required.issubset(entries) or entries.keys() - allowed:
        raise InstallationError("Unexpected restore Git administration. Preserve the reservation and inspect it.")
    for name in (_DIRECTORIES | {_CONTROL, _PROJECTS}).intersection(entries):
        if not (git / name).is_dir():
            raise InstallationError("Changed restore Git directory.")
    if read_owned_file(git / "HEAD", maximum=128) != b"ref: refs/heads/main\n":
        raise InstallationError("Restore requires the original unborn Git HEAD.")
    config = read_owned_file(git / "config", maximum=4096).splitlines()
    if (
        not config
        or config[0] != b"[core]"
        or {line.strip() for line in config[1:]}
        - {
            b"repositoryformatversion = 0",
            b"filemode = true",
            b"filemode = false",
            b"bare = false",
            b"logallrefupdates = true",
            b"ignorecase = true",
            b"symlinks = false",
            b"precomposeunicode = true",
            b"precomposeunicode = false",
        }
    ):
        raise InstallationError("Unexpected restore Git configuration.")
    return {name: value for name, value in entries.items() if name in required}


def unused_staging(root: Path, workspace_id: str) -> dict[str, str]:
    """Capture the exact objects authorized for removal by the terminal transition."""
    if list(root.iterdir()):
        if set(root.iterdir()) != {root / ".git"}:
            raise InstallationError("Unexpected files at unused staging.")
        fresh_git(root, workspace_id, staged=True)
    return _inventory(root)


def remove_staging(root: Path, owned: dict[str, str]) -> None:
    """Retry after any subset of verified unlinks. Never remove a new occupant."""
    try:
        root.lstat()
    except FileNotFoundError:
        sync_directory(root.parent)
        return
    remaining = _inventory(root)
    if not remaining.items() <= owned.items():
        raise InstallationError("Unused staging changed. Preserve the remaining objects.")
    for name in sorted(remaining, key=lambda value: len(Path(value).parts), reverse=True):
        path = root / name
        if path.is_dir():
            path.rmdir()
        else:
            path.unlink()
        sync_directory(path.parent)
