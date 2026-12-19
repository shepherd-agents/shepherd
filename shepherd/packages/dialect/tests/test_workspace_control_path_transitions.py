"""A native task cannot publish a replacement that checkout cannot represent."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import shepherd as sp
from vcs_core import UnsupportedOverlayEntryError
from vcs_core.runtime_api import initialize_project
from vcs_core.testing import read_checkpoint

from shepherd_dialect.workspace_control import RunStartError

pytestmark = [pytest.mark.prepared_native, pytest.mark.workspace_native_jail]

_SOURCE = """from pathlib import Path
from shepherd import GitRepo

def change(repo: GitRepo, kind: str) -> None:
    path = Path("data")
    if kind == "expand":
        path.unlink()
        path.mkdir()
        (path / "item").write_text("new")
    elif kind == "collapse":
        (path / "item").unlink()
        path.rmdir()
        path.write_text("new")
    else:
        (path / "item" if path.is_dir() else path).write_text("ordinary")
"""


@pytest.mark.parametrize(
    ("kind", "leaf", "direction"),
    [("expand", "data", "file-to-directory"), ("collapse", "data/item", "directory-to-file")],
)
def test_native_child_refuses_path_replacement_and_can_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kind: str,
    leaf: str,
    direction: str,
) -> None:
    monkeypatch.setenv("VCS_CORE_HOME", str(tmp_path / "private"))
    project = tmp_path / "project"
    path = project / leaf
    path.parent.mkdir(parents=True)
    path.write_text("old")
    initial = path.stat()
    initialize_project(project, adoption="worktree", init_git=True, require_git=True)
    with sp.open(project, backend="copy") as ws:
        ws.tasks.register_source(task_id="shape", module="path_shape", source_text=_SOURCE, entrypoint="change")
        basis = ws.git_repo()
        checkpoint = read_checkpoint(ws.mg.store._repo)[0]
        with pytest.raises(RunStartError, match=direction) as caught:
            ws.run("shape", repo=basis, kind=kind, placement="jail")
        cause = caught.value.__cause__
        assert isinstance(cause, UnsupportedOverlayEntryError)
        assert cause.path == "data"
        assert cause.kind == direction
        assert "new, non-conflicting path" in str(cause)
        (summary,) = ws.runs.list()
        failed = ws.runs[summary.run_ref].record
        assert failed.status == "failed"
        assert failed.outputs == {}
        assert failed.error == {"type": "UnsupportedOverlayEntryError", "message": str(cause)}
        assert failed.terminalization.world_disposition == "discarded"
        assert failed.task_executions[0].executor_kind == "confined_process"
        (child,) = ws.mg.store.scope_registry_entries()
        assert child.status == "discarded"
        assert not ws.mg.store.ref_exists(child.ref)
        assert not ws.mg._filesystem_overlay_substrate().has_overlay_layer(child.name)
        assert not ws.mg.recovery_inventory().items
        assert ws.git_repo().basis.head == basis.basis.head
        assert ws.read_text(leaf) == "old"
        assert read_checkpoint(ws.mg.store._repo)[0] == checkpoint
    assert "open scope(s)" not in caplog.text
    assert path.read_text() == "old"
    assert path.stat().st_ino == initial.st_ino
    assert path.stat().st_mtime_ns == initial.st_mtime_ns
    show = [Path(sys.executable).with_name("shepherd"), "run", "show", summary.run_ref]
    human = subprocess.check_output(show, cwd=project, text=True, timeout=90)
    assert str(cause) in human
    assert "Traceback" not in human
    machine = json.loads(subprocess.check_output([*show, "--json"], cwd=project, text=True, timeout=90))
    assert machine["error"] == failed.error
    assert machine["outputs"] == {}
    with sp.open(project, backend="copy") as ws:
        assert ws.runs[summary.run_ref].record == failed
        assert not ws.mg.recovery_inventory().items
        follow = ws.run("shape", repo=ws.git_repo(), kind="ordinary", placement="jail")
        assert follow.record.enforcement == "jail"
        assert follow.changed_paths == (leaf,)
        follow.select()
        assert ws.read_text(leaf) == "ordinary"
    assert path.read_text() == "old"
    core = Path(sys.executable).with_name("vcs-core")
    for count in (1, 0):
        result = subprocess.run([core, "push"], cwd=project, capture_output=True, text=True, check=True, timeout=90)
        assert f"Physical writes: {count}" in result.stdout
        assert path.read_text() == "ordinary"
    with sp.open(project, backend="copy") as ws:
        assert ws.runs[follow.run_ref].output_state == "selected"
        assert ws.read_text(leaf) == "ordinary"
        assert not ws.mg.recovery_inventory().items
