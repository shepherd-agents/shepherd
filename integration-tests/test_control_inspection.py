"""Exercise direct access through both the facade and its core control view."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from vcs_core.runtime_api import detached_core, initialize_project

import shepherd as sp

if TYPE_CHECKING:
    from pathlib import Path


def test_control_cannot_spend_or_pin(tmp_path: Path) -> None:
    """Closing inspection preserves the original proposal and exact decision right."""
    project = tmp_path / "project"
    project.mkdir()
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert setup.workspace_id
    with sp.open(project, backend="copy") as ws:
        pending = ws.edit("new.txt", "new").run_ref
    with sp.open(project, activate=False) as ws:
        scope = ws.runs[pending].output().identity.scope_name
        with pytest.raises(RuntimeError):
            ws.mg.discard_retained_output(scope, parent=ws.mg.ground)
        with pytest.raises(RuntimeError):
            ws.mg.store.advance_materialized()
        with pytest.raises(RuntimeError):
            ws.mg.read_binding_snapshot(("workspace",))
        with pytest.raises(RuntimeError):
            ws.mg.push()
        with pytest.raises(RuntimeError):
            ws.mg.fork(ws.mg.ground, "test")
    for maintenance in (False, True):
        core = detached_core(setup.workspace_id, substrates=[])
        if maintenance:
            core.begin_maintenance()
        else:
            core.begin_inspection()
        try:
            with pytest.raises(RuntimeError):
                core.select_retained_output(scope, parent=core.ground)
            with pytest.raises(RuntimeError):
                core.release_retained_output(scope, parent=core.ground)
        finally:
            core.end_control()
    with sp.open(project, backend="copy") as ws:
        assert ws.runs[pending].output().state == "unconsumed"
        ws.runs[pending].select()
        assert ws.read_text("new.txt") == "new"


def test_explicit_trace_repair_keeps_pending_decision(tmp_path: Path) -> None:
    """A hot trace journal may be rolled back only during exclusive, identified maintenance."""
    import json
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    project = tmp_path / "project"
    project.mkdir()
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert setup.workspace_id
    command = Path(sys.executable).with_name("shepherd")

    def repair() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [command, "run", "repair", "--workspace", setup.workspace_id, "--trace", "--json"],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
        )

    with sp.open(project, backend="copy") as ws:
        pending = ws.edit("new.txt", "new").run_ref
        path = ws.trace_store_path
        assert repair().returncode != 0
    shutil.rmtree(project)
    spill = """
import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute("PRAGMA synchronous=FULL")
db.execute("PRAGMA cache_size=2")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE meta SET value='never committed'")
db.executemany("INSERT INTO meta VALUES (?,zeroblob(8192))",[(str(i),) for i in range(30)])
os._exit(85)
"""
    assert subprocess.run([sys.executable, "-I", "-c", spill, path], check=False).returncode == 85

    def files() -> dict:
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in path.parent.iterdir() if p.is_file()}

    before = files()
    info = json.loads(
        subprocess.check_output([command, "workspace", "info", setup.workspace_id, "--json"], cwd=tmp_path)
    )
    assert "rollback" in info["diagnostic"]
    assert "--trace" in info["next"]
    assert before == files()
    for _ in range(2):
        result = repair()
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["pending_runs"] == [pending]
    restored = tmp_path / "restored"
    subprocess.run([command, "workspace", "restore", setup.workspace_id, restored], cwd=tmp_path, check=True)
    with sp.open(restored, backend="copy") as ws:
        ws.runs[pending].select()
        assert ws.read_text("new.txt") == "new"
    path.unlink()
    assert repair().returncode != 0
    assert not path.exists()
