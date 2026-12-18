# under-test: vcs_core._workspace_adoption
"""Claimed setup recovers one initial adoption across process death."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from vcs_core import InvalidRepositoryStateError, Store, VcsCore
from vcs_core import _workspace_adoption as adoption
from vcs_core.runtime_api import detached_core, initialize_project, restore_installation
from vcs_core.testing import read_checkpoint


def _child(project: Path, stop: str, resume: str, source: adoption.AdoptionSource) -> None:
    target, method, after = {
        "before": (Store, "begin_operation", False),
        "reserved": (Store, "_emit_effect_to_ref", False),
        "started": (Store, "begin_operation", True),
        "effect": (Store, "append_operation_effect", True),
        "completed": (Store, "_emit_effect_to_ref", True),
        "scalar": (adoption, "_select_workspace_adoption_state", False),
        "world": (VcsCore, "_finish_workspace_authority", False),
        "checkpoint": (Store, "advance_materialized", False),
        "cursor": (Store, "advance_materialized", True),
        "release": (VcsCore, "_release_workspace_authority", False),
        "released": (VcsCore, "_finish_workspace_authority", True),
        "": (Store, "begin_operation", False),
    }[stop]
    original = getattr(target, method)

    def intercept(*args, **kwargs):
        if stop == "completed" and kwargs.get("effect_type") != "OperationCompleted":
            return original(*args, **kwargs)
        if stop and not after:
            os._exit(43)
        result = original(*args, **kwargs)
        if stop:
            os._exit(43)
        return result

    with patch.object(target, method, intercept):
        result = initialize_project(project, adoption=source, require_git=True, init_git=True, resume=resume or None)
    print(result.workspace_id)


def _run(project: Path, stop: str = "", resume: str = "", source: str = "worktree") -> str:
    result = subprocess.run(
        [sys.executable, __file__, str(project), stop, resume, source],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == (43 if stop else 0), result.stderr
    return result.stdout.strip()


def _state(project: Path) -> tuple[str, Store]:
    (marker,) = (project / ".git/vcs-core/projects").iterdir()
    identifier = marker.read_text().strip()
    folder = Path(os.environ["VCS_CORE_HOME"]) / "workspaces" / identifier
    assert json.loads((folder / "installation.json").read_text())["setup_phase"] == "claimed"
    return identifier, Store.open_existing(str(folder / "store"))


@pytest.mark.parametrize(
    "stop",
    ["before", "reserved", "started", "effect", "completed", "scalar", "world", "checkpoint", "cursor", "released"],
)
def test_one_adoption_survives_process_loss(tmp_path: Path, stop: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    if stop != "cursor":
        (project / "data").write_text("private")
        (project / "data").chmod(0o600)
    source = "git-head" if stop == "world" else "worktree"
    if source == "git-head":
        for args in [
            ["init", "--template="],
            ["add", "data"],
            ["-c", "user.name=test", "-c", "user.email=test@test", "commit", "-m", "init"],
        ]:
            subprocess.run(["git", *args], cwd=project, check=True)
    _run(project, stop=stop, source=source)
    identifier, store = _state(project)
    prior = store.log()[0].oid
    checkpoint = read_checkpoint(store._repo)[0]
    assert _run(project, resume=identifier, source=source) == identifier
    core = VcsCore(str(project))
    assert core.list_workspace_authority_pending() == ()
    assert core._selected_workspace_tree() is not None
    assert not store.list_operation_refs()
    assert adoption.materialized_matches_ground(store)
    assert [commit.metadata["type"] for commit in store.log()] == [
        "OperationCompleted",
        "WorkspaceBaselineAdopt",
        "OperationStarted",
        "Init",
    ]
    if stop not in ("before", "reserved", "started", "effect", "completed"):
        assert store.log()[0].oid == prior
    selected, descriptor = read_checkpoint(store._repo)
    if stop in ("checkpoint", "cursor", "released"):
        assert selected == checkpoint
    if stop != "cursor":
        assert store.read_workspace_file(store.GROUND_REF, "data") == b"private"
        assert descriptor["identity"]["physical_modes"] == {"data": 0o600}
    assert _run(project, source=source) == identifier
    assert read_checkpoint(store._repo)[0] == selected
    assert len(store.log()) == 4


def test_loss_after_both_cursors_still_releases_authority_before_restore(tmp_path: Path) -> None:
    project = tmp_path / "original"
    project.mkdir()
    (project / "saved").write_bytes(b"private")
    (project / "saved").chmod(0o600)
    _run(project, stop="release")
    identifier, store = _state(project)
    assert adoption.materialized_matches_ground(store)
    before = read_checkpoint(store._repo)
    assert before[1]["identity"]["source_kind"] == "selected"
    assert list((Path(store.repo_path) / "workspace-authority/pending").glob("*.json"))
    assert _run(project, resume=identifier) == identifier
    assert read_checkpoint(store._repo) == before
    shutil.rmtree(project)
    assert detached_core(identifier, substrates=[]).list_workspace_authority_pending() == ()
    destination = tmp_path / "restored"
    restore_installation(identifier, destination, retire_attempt=None, validate=lambda _: None)
    assert (destination / "saved").read_bytes() == b"private"
    assert (destination / "saved").stat().st_mode & 0o777 == 0o600


def test_resume_never_consumes_foreign_pending_or_changed_inputs(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    path = project / "input"
    path.write_text("original")
    _run(project, stop="checkpoint")
    identifier, store = _state(project)
    before = store.log()
    path.write_text("changed")
    with pytest.raises(InvalidRepositoryStateError, match="inputs"):
        initialize_project(project, adoption="worktree", resume=identifier)
    path.write_text("original")
    (pending,) = (Path(store.repo_path) / "workspace-authority/pending").glob("*.json")
    original = pending.read_bytes()
    pending.write_text(json.dumps({**json.loads(original), "source_operation_id": "foreign"}))
    with pytest.raises(InvalidRepositoryStateError):
        initialize_project(project, adoption="worktree", resume=identifier)
    assert not adoption.materialized_matches_ground(store)
    assert store.log() == before
    pending.write_bytes(original)
    assert _run(project, resume=identifier) == identifier


if __name__ == "__main__":
    _child(Path(sys.argv[1]), *sys.argv[2:])
