# under-test: vcs_core._host_locks
"""Process boundaries for hierarchical physical ownership."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from vcs_core import InvalidRepositoryStateError
from vcs_core import _host_locks as locks


def test_rank_inversion_and_private_root(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    with (
        locks.installation_lock(tmp_path),
        pytest.raises(InvalidRepositoryStateError, match="order"),
        locks.namespace_lock(project),
    ):
        pytest.fail("lock inversion")
    with (
        locks.installation_lock(tmp_path, shared=True),
        pytest.raises(InvalidRepositoryStateError),
        locks.installation_lock(tmp_path),
    ):
        pytest.fail("unsafe lock upgrade")
    with locks.installation_lock(tmp_path), locks.installation_lock(tmp_path, shared=True):
        assert locks.holds_lock(locks.LockRank.INSTALLATION, tmp_path)


def test_namespace_survives_sanitized_child_with_other_home(tmp_path: Path) -> None:
    first, sibling = tmp_path / "first", tmp_path / "sibling"
    script = """
from pathlib import Path
import sys
from vcs_core import _host_locks as locks
from vcs_core._host_locks import WorkspaceBusyError, namespace_lock
locks._NAMESPACE_WAIT = 0.2
for name in sys.argv[1:]:
    try:
        with namespace_lock(Path(name)):
            print("acquired")
    except WorkspaceBusyError:
        print("busy")
"""
    # Sibling concurrency is subject to conservative fixed-table collisions.
    for index in range(20):
        first = tmp_path / f"first-{index}"
        sibling = tmp_path / f"sibling-{index}"
        one, two = locks._buckets(first), locks._buckets(sibling)
        if all(one[bucket] and two[bucket] for bucket in one.keys() & two.keys()):
            break
    else:
        pytest.fail("cannot construct noncolliding sibling fixture")
    child = first / "child"
    child.mkdir(parents=True)
    sibling.mkdir()
    with locks.namespace_lock(first):
        result = subprocess.run(
            [sys.executable, "-c", script, str(first), str(child), str(tmp_path), str(sibling)],
            timeout=20,
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "TMPDIR": str(sibling), "HOME": str(sibling), "XDG_RUNTIME_DIR": str(sibling)},
        )
        assert result.stdout.splitlines() == ["busy", "busy", "busy", "acquired"]


def test_namespace_outlasts_transient_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    root = tmp_path / "private"
    monkeypatch.setattr(locks, "_namespace_root", lambda: root)
    parent = tmp_path / "parent"
    parent.mkdir()
    contender, occupied = parent / "one", parent / "two"
    buckets = locks._buckets(occupied)
    monkeypatch.setattr(locks, "_buckets", lambda _target: buckets)
    attempted = Event()
    acquired = Event()
    original = locks._flock

    def signal(fd: int, path: Path, *, shared: bool, blocking: bool) -> None:
        attempted.set()
        original(fd, path, shared=shared, blocking=blocking)

    def acquire() -> None:
        with locks.namespace_lock(contender):
            acquired.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with locks.namespace_lock(occupied):
            monkeypatch.setattr(locks, "_flock", signal)
            waiter = pool.submit(acquire)
            assert attempted.wait(timeout=5)
            assert not acquired.wait(timeout=0.25)
        waiter.result(timeout=5)
        assert acquired.is_set()


def test_namespace_rechecks_lost_bucket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, target = tmp_path / "buckets", tmp_path / "project"
    target.mkdir()
    monkeypatch.setattr(locks, "_namespace_root", lambda: root)
    original = locks._flock
    swept = False

    def sweep(fd: int, path: Path, *, shared: bool, blocking: bool) -> None:
        nonlocal swept
        original(fd, path, shared=shared, blocking=blocking)
        if not swept:
            swept = True
            path.unlink()

    monkeypatch.setattr(locks, "_flock", sweep)
    with locks.namespace_lock(target):
        assert swept
        assert len(list(root.iterdir())) == len(locks._buckets(target))
    bucket = next(root.iterdir())
    bucket.unlink()
    bucket.symlink_to(target)
    with pytest.raises(OSError), locks.namespace_lock(target):
        pytest.fail("linked lock accepted")
