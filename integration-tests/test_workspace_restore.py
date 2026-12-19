"""Real process boundaries for managed history, read-only review and restore."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from shepherd2.trace_store import SQLiteTraceStore
from vcs_core.runtime_api import initialize_project

import shepherd as sp

if TYPE_CHECKING:
    import pytest

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "scripts" / "testing" / "installed_workspace_restore.py"
SHELL = Path(sys.executable).with_name("shepherd")
WRITER = """
import json, shepherd as sp
with sp.open(".", backend="copy") as ws:
    first = ws.edit("settings.json", '{"enabled": true}')
    second = ws.edit("settings.json", '{"enabled": false}')
    second.select()
    print(json.dumps([ws.ref.to_payload(), first.ref.to_payload(), second.run_ref]))
"""
READER = """
import json, sys
from pathlib import Path
import shepherd as sp
from unittest.mock import patch

identity, earlier, latest = json.loads(sys.argv[1])
with patch("vcs_core.VcsCore.activate", side_effect=AssertionError("reader activated")):
    with sp.open(".", activate=False) as ws:
        assert ws.ref == sp.WorkspaceRef.from_payload(identity)
        assert ws.workspace_path == Path.cwd()
        (task,) = ws.tasks.list()
        assert ws.tasks.get(f"{task.task_id}@{task.version}").version == task.version
        print(json.dumps([task.to_json(), ws.tasks.describe(f"{task.task_id}@{task.version}")]))
        assert len(ws.runs.list()) == 2
        earlier = sp.RunRef.from_payload(earlier)
        assert ws.runs.show("@latest").run_ref == latest
        first = ws.runs[earlier]
        assert first.record == ws.runs.show(earlier)
        assert ws.runs[earlier.id].record == first.record
        assert first.refresh().record == first.record
        assert first.trace().run_ref == earlier.id
        assert first.output_state == "unconsumed"
        assert first.read_json("settings.json") == {"enabled": True}
        assert first.output().refresh().read_json("settings.json") == {"enabled": True}
        second = ws.runs[latest]
        assert second.status == "retained"
        assert second.output_state == "selected"
        assert second.read_json("settings.json") == ws.read_json("settings.json") == {"enabled": False}
        assert not Path("settings.json").exists()
        for key in [latest[:-1], "run-", "missing"]:
            try:
                ws.runs[key]
            except KeyError:
                continue
            raise AssertionError(key)
"""


def _run(project: Path, *command: str | Path) -> str:
    result = subprocess.run(command, cwd=project, capture_output=True, text=True, timeout=300, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _inventory(root: Path) -> dict:
    rows = {}
    for path in root.rglob("*"):
        info = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if stat.S_ISREG(info.st_mode) else None
        rows[path.relative_to(root)] = (info.st_mode, info.st_mtime_ns, info.st_ino, info.st_size, digest)
    return rows


def test_review_across_processes_with_readonly_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Read selected and retained results under a non-writable home without publishing any pin."""
    project = tmp_path / "original"
    project.mkdir()
    home = tmp_path / "store"
    monkeypatch.setenv("VCS_CORE_HOME", str(home))
    monkeypatch.setenv("VCS_CORE_CACHE_HOME", str(tmp_path / "cache"))
    _run(project, "git", "init", "--quiet", "--template=")
    _run(project, SHELL, "init", "--backend", "copy")
    saved = _run(project, sys.executable, "-I", "-c", WRITER)
    _, run, _ = json.loads(saved)
    mode = {path: stat.S_IMODE(path.lstat().st_mode) for path in (home, *home.rglob("*")) if not path.is_symlink()}
    try:
        for path, bits in mode.items():
            path.chmod(bits & ~0o222)
        before = _inventory(tmp_path)
        summary, description = json.loads(_run(project, sys.executable, "-I", "-c", READER, saved))
        assert description["task"]["task_id"] == summary["task_id"]
        ref = f"{summary['task_id']}@{summary['version']}"
        assert json.loads(_run(project, SHELL, "task", "list", "--json")) == [summary]
        assert json.loads(_run(project, SHELL, "task", "show", ref, "--json")) == description
        assert _inventory(tmp_path) == before
        assert json.loads(_run(project, SHELL, "run", "repair", "--seal", run["id"], "--json"))["status"] == "retained"
        assert _inventory(tmp_path) == before
    finally:
        for path, bits in mode.items():
            path.chmod(bits, follow_symlinks=False)


def test_restore_and_continue_after_losing_project(tmp_path: Path) -> None:
    """Restore both pending origins through the installed client and continue after restart."""
    outcome = json.loads(_run(tmp_path, sys.executable, "-I", CLIENT, "--backend", "copy"))
    assert outcome["identity"]["id"].startswith("ws-")
    assert len({outcome[k] for k in ("first", "chosen", "captured", "caller", "local", "successor")}) == 6


def test_managed_inspection_excludes_cooperating_trace_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the installation locked across the gap between deferred BEGIN and the first query."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "note").write_text("trace owner")
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    root = setup.repository.parent
    path = setup.repository / "shepherd" / "trace.sqlite"
    path.parent.mkdir(exist_ok=True)
    replacement = tmp_path / "replacement.sqlite"
    for database in (path, replacement):
        with SQLiteTraceStore(database):
            pass

    # A synthetic maintenance peer cooperates by taking exclusive ownership of
    # the same installation directory before changing the mode or the pathname.
    source = """
import fcntl, os, sqlite3, sys
directory, target, replacement = sys.argv[1:]
fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("busy")
else:
    db = sqlite3.connect(target, timeout=0)
    try:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    finally:
        db.close()
    os.replace(replacement, target)
    print("changed")
finally:
    os.close(fd)
"""

    def peer() -> str:
        return _run(tmp_path, sys.executable, "-I", "-c", source, root, path, replacement).strip()

    connect = sqlite3.connect
    phases = []

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if sql == "BEGIN":
                assert self.in_transaction
                assert peer() == "busy"
                phases.append("after begin")
            return cursor

        def close(self):
            super().close()
            assert peer() == "busy"
            phases.append("after close")

    def observe(*args, **kwargs):
        assert peer() == "busy"
        phases.append("after validation")
        return connect(*args, factory=ObservedConnection, **kwargs)

    before = _inventory(root)
    with sp.open(project, activate=False) as ws:
        assert ws.trace_store_path == path
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", observe)
            with SQLiteTraceStore.open_readonly(ws.trace_store_path) as db:
                digest = db.snapshot_digest()
                assert peer() == "busy"
                assert db.snapshot_digest() == digest
        assert phases == ["after validation", "after begin", "after close"]
        assert peer() == "busy"
    assert _inventory(root) == before
    identity = replacement.stat().st_ino
    assert peer() == "changed"
    assert path.stat().st_ino == identity
