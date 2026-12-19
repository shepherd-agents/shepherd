"""Observe real Git indexes without letting a reference probe mask a write."""

from __future__ import annotations

import hashlib
import os
import subprocess
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


def git(project: Path, *args: str) -> bytes:
    """Keep optional writes off for independent probes and fixture construction."""
    return subprocess.check_output(
        ["git", *args], cwd=project, timeout=20, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    )


def _active(project: Path) -> Path | None:
    raw = git(project, "rev-parse", "--shared-index-path").removesuffix(b"\n")
    if not raw:
        return None
    active = (project / os.fsdecode(raw)).resolve(strict=True)
    assert active.parent == project / ".git"
    assert active.name.startswith("sharedindex.")
    return active


def seed_repository(project: Path, *, split: bool) -> None:
    """Retain a genuine inactive generation and a distinct active one."""
    git(project, "init", "--quiet", "--template=")
    if split:
        git(project, "config", "splitIndex.sharedIndexExpire", "never")
        git(project, "update-index", "--split-index")
        inactive = _active(project)
        assert inactive
        git(project, "update-index", "--no-split-index")
    git(project, "add", ".")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")
    if split:
        git(project, "update-index", "--split-index")
        active = _active(project)
        assert active
        assert active != inactive
        assert active.read_bytes() != inactive.read_bytes()
    else:
        assert _active(project) is None


def inventory(root: Path) -> dict[Path, tuple[int, int, bytes | None, int]]:
    """Record every index byte, including shared generations and their exact timestamps."""
    rows = {}
    for path in root.rglob("*"):
        info = path.lstat()
        content = None
        if path.is_file():
            if path.parent.name == ".git" and (path.name == "index" or path.name.startswith("sharedindex.")):
                content = path.read_bytes()
            else:
                content = hashlib.sha256(path.read_bytes()).digest()
        rows[path.relative_to(root)] = (info.st_ino, info.st_mode, content, info.st_mtime_ns)
    return rows


def _staged(project: Path) -> tuple[bytes, bytes]:
    return git(project, "ls-files", "--stage", "-z"), git(project, "diff", "--cached", "--raw", "-z")


@contextmanager
def preserved(root: Path, project: Path, *, setup: bool = False, writer_store: Path | None = None) -> Iterator[None]:
    """Measure only the operation and close. Git probes can themselves refresh the active mtime."""
    indexed = (project / ".git/index").is_file()
    active = _active(project) if indexed else None
    staged = _staged(project) if indexed else None
    before = inventory(root)
    yield
    after = inventory(root)
    if indexed:
        assert _active(project) == active
        assert _staged(project) == staged

    timestamp_only = set()
    if active is not None:
        timestamp_only.add(active.relative_to(root))
    if setup:
        # Setup creates the workspace claim and its lock under Git administration.
        administration = (project / ".git").relative_to(root)
        control = administration / "vcs-core"
        assert control not in before
        assert control in after
        after = {key: row for key, row in after.items() if not key.is_relative_to(control)}
        timestamp_only.add(administration)
    if writer_store is not None:
        # Real push acquires and releases session.lock. All durable contents
        # and metadata, including each lock file still present, must survive.
        timestamp_only.add(writer_store.relative_to(root))
    assert before.keys() == after.keys()
    for key, observed in before.items():
        if key in timestamp_only:
            assert observed[:-1] == after[key][:-1], key
        else:
            assert observed == after[key], key
