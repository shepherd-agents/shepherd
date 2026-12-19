"""Per-scope advisory lock tests."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
from commons_vcs.backends.git import GitBackend, ScopeLockTimeoutError

SCOPE_A = "sha256:" + "a" * 64
SCOPE_B = "sha256:" + "b" * 64


def test_same_scope_lock_serializes_processes(tmp_path: Path) -> None:
    """A contender acquires only after the holder releases, however slowly either process starts.

    The holder keeps the lock until the contender has announced its attempt, then a further 0.2 s,
    and records its release time; timing from the contender's own start would let a slow
    interpreter start (under coverage, say) consume the hold.
    """
    repo_path = tmp_path / "repo"
    GitBackend.init(repo_path)
    marker = tmp_path / "locked"
    attempting = tmp_path / "attempting"
    released = tmp_path / "released"

    holder = """
import sys
import time
from pathlib import Path
from commons_vcs.backends.git import GitBackend

repo_path, scope_id, marker, attempting, released = sys.argv[1:6]
backend = GitBackend.open(repo_path)
with backend.scope_lock(scope_id):
    Path(marker).write_text("locked")
    deadline = time.monotonic() + 10
    while not Path(attempting).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    Path(released).write_text(repr(time.monotonic()))
"""
    contender = """
import sys
import time
from pathlib import Path
from commons_vcs.backends.git import GitBackend

repo_path, scope_id, attempting = sys.argv[1:4]
backend = GitBackend.open(repo_path)
started = time.monotonic()
Path(attempting).write_text("attempting")
with backend.scope_lock(scope_id, timeout=5.0):
    acquired = time.monotonic()
print(f"{started!r} {acquired!r}")
"""

    cwd = str(Path(__file__).resolve().parent.parent)
    p1 = subprocess.Popen(
        [sys.executable, "-c", holder, str(repo_path), SCOPE_A, str(marker), str(attempting), str(released)], cwd=cwd
    )
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()

    p2 = subprocess.run(
        [sys.executable, "-c", contender, str(repo_path), SCOPE_A, str(attempting)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    assert p1.wait(timeout=10) == 0
    started, acquired = (float(value) for value in p2.stdout.split())
    # time.monotonic() is one host-wide clock on the supported platforms, so the stamps compare.
    assert acquired >= float(released.read_text())
    assert acquired - started >= 0.2


def test_scope_lock_timeout(tmp_path: Path) -> None:
    backend = GitBackend.init(tmp_path / "repo")
    with backend.scope_lock(SCOPE_A, timeout=0.1):
        second = GitBackend.open(tmp_path / "repo")
        with pytest.raises(ScopeLockTimeoutError), second.scope_lock(SCOPE_A, timeout=0.05):
            pass


def test_distinct_scope_locks_do_not_block(tmp_path: Path) -> None:
    backend = GitBackend.init(tmp_path / "repo")
    with backend.scope_lock(SCOPE_A, timeout=0.1):
        other = GitBackend.open(tmp_path / "repo")
        started = time.monotonic()
        with other.scope_lock(SCOPE_B, timeout=0.1):
            pass
        assert time.monotonic() - started < 0.05
