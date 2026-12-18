# under-test: vcs_core._workspace_disposal
"""Disposal never borrows authority from a path or a later occupant."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path

import pygit2
import pytest
from vcs_core import InvalidRepositoryStateError, Store, VcsCore, build_builtin_substrate_context
from vcs_core import _workspace_disposal as disposal
from vcs_core.runtime_api import initialize_project
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate


def _install(project: Path) -> tuple[str, Path]:
    project.mkdir()
    subprocess.run(["git", "-C", str(project), "init", "-q", "--template="], check=True)
    (project / "user").write_text("preserved")
    result = initialize_project(project, adoption="worktree")
    assert result.workspace_id is not None
    return result.workspace_id, result.repository


def _validate(workspace_id: str) -> str:
    assert workspace_id.startswith("ws-")
    return "unchanged-dialect-facts"


def _token(workspace_id: str) -> str:
    return disposal.disposal_token(workspace_id, validate=_validate)


def _dispose(workspace_id: str, token: str) -> None:
    disposal.dispose(workspace_id, token, validate=_validate)


def _marker(project: Path) -> Path:
    (marker,) = (project / ".git/vcs-core/projects").iterdir()
    return marker


def test_confirmed_disposal_preserves_neighbors_and_ordinary_files(tmp_path: Path) -> None:
    project = tmp_path / "project"
    workspace_id, store = _install(project)
    neighbor = tmp_path / "neighbor"
    _, other = _install(neighbor)
    marker = _marker(project)
    before = (_marker(neighbor).read_bytes(), (other / "identity.json").read_bytes())
    # A link inside disposable data must never become authority over its target.
    (store / "link").symlink_to(other, target_is_directory=True)
    token = _token(workspace_id)
    assert marker.exists()
    with pytest.raises(InvalidRepositoryStateError, match="stale"):
        _dispose(workspace_id, "")
    assert _token(workspace_id) == token
    _dispose(workspace_id, token)
    assert not marker.exists()
    assert not store.parent.exists()
    assert (project / "user").read_text() == "preserved"
    assert (project / ".git/HEAD").exists()
    assert (_marker(neighbor).read_bytes(), (other / "identity.json").read_bytes()) == before


def test_live_and_uncertain_cache_block_but_idle_eviction_keeps_consent(tmp_path: Path) -> None:
    project = tmp_path / "project"
    workspace_id, repo = _install(project)
    store = Store.open_existing(str(repo))
    context = build_builtin_substrate_context(store, workspace=project, config={"backend": "copy"})
    owner = VcsCore(str(project), store=store, substrates=[MarkerSubstrate(context), FilesystemSubstrate(context)])
    owner.activate()
    try:
        with pytest.raises(InvalidRepositoryStateError, match="active"):
            _token(workspace_id)
    finally:
        owner.deactivate(warn_on_open_scopes=False)
    token = _token(workspace_id)
    (render,) = (repo / "runtime/snapshots").iterdir()
    fd = os.open(render, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with pytest.raises(InvalidRepositoryStateError, match="active workspace renders"):
            _dispose(workspace_id, token)
    finally:
        os.close(fd)
    foreign = render.parent / ("a" * 40)
    foreign.mkdir()
    with pytest.raises(InvalidRepositoryStateError, match="render ownership"):
        _dispose(workspace_id, token)
    foreign.rmdir()
    shutil.rmtree(render)
    assert _token(workspace_id) == token
    _dispose(workspace_id, token)
    assert not repo.exists()


def test_confirmation_covers_registration_history_and_dialect_facts(tmp_path: Path) -> None:
    project = tmp_path / "project"
    workspace_id, store = _install(project)
    token = _token(workspace_id)
    with pytest.raises(InvalidRepositoryStateError, match="stale"):
        disposal.dispose(workspace_id, token, validate=lambda _: "changed-dialect")
    repo = pygit2.Repository(str(store / "world-vectors/substrates/shepherd-tasks.git"))
    ref = repo.references.create("refs/fixtures/reg", repo.create_blob(b"registration-one"))
    with pytest.raises(InvalidRepositoryStateError, match="stale"):
        _dispose(workspace_id, token)
    token = _token(workspace_id)
    ref.set_target(repo.create_blob(b"registration-two"))
    with pytest.raises(InvalidRepositoryStateError, match="stale"):
        _dispose(workspace_id, token)
    assert _marker(project).read_text().strip() == workspace_id
    assert store.exists()


def test_ambiguous_ownership_and_recovery_refuse_before_start(tmp_path: Path) -> None:
    project = tmp_path / "project"
    workspace_id, store = _install(project)
    marker = _marker(project)
    record = store.parent / "installation.json"
    before = record.read_bytes()
    token = _token(workspace_id)
    dirty = store / "dirty"
    dirty.write_text("unknown")
    with pytest.raises(InvalidRepositoryStateError):
        _dispose(workspace_id, token)
    dirty.unlink()
    marker.unlink()
    with pytest.raises(InvalidRepositoryStateError, match="association"):
        _dispose(workspace_id, token)
    assert record.read_bytes() == before
    assert store.exists()


def test_verified_detachment_does_not_recreate_git_or_touch_old_path(tmp_path: Path) -> None:
    project = tmp_path / "project"
    workspace_id, store = _install(project)
    old = _token(workspace_id)
    shutil.rmtree(project)
    with pytest.raises(InvalidRepositoryStateError, match="stale"):
        _dispose(workspace_id, old)
    token = _token(workspace_id)
    _dispose(workspace_id, token)
    assert not project.exists()
    assert not store.parent.exists()


@pytest.mark.parametrize("boundary", ["erase", "locator", "unlinked", "retired"])
def test_interrupted_disposal_protects_reused_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    project = tmp_path / "project"
    workspace_id, store = _install(project)
    marker = _marker(project)
    token = _token(workspace_id)

    def interrupt(*args, **kwargs):
        raise OSError("simulated interruption")

    original = disposal.release_locator

    def stop_after_unlink(*args, **kwargs):
        original(*args, **kwargs)
        interrupt()

    def stop_before_erase(item, *, erase=False):
        if erase:
            interrupt()
        check(item, erase=erase)

    check = disposal._check_store
    with monkeypatch.context() as patch:
        if boundary == "erase":
            patch.setattr(disposal, "_check_store", stop_before_erase)
        if boundary == "locator":
            patch.setattr(disposal, "release_locator", interrupt)
        if boundary == "unlinked":
            patch.setattr(disposal, "release_locator", stop_after_unlink)
        if boundary == "retired":
            patch.setattr(disposal, "_finish", interrupt)
        with pytest.raises(OSError, match="simulated interruption"):
            _dispose(workspace_id, token)
    assert store.exists() == (boundary == "erase")
    assert _token(workspace_id) == token
    with pytest.raises(InvalidRepositoryStateError, match=r"stale|confirmation|Confirmation"):
        _dispose(workspace_id, "wrong")
    if store.parent.exists():
        record = json.loads((store.parent / "installation.json").read_text())
        assert record["pending_disposal"]["token"] == token
    released = boundary in {"unlinked", "retired"}
    assert marker.exists() != released
    with monkeypatch.context() as competitor:
        competitor.setenv("VCS_CORE_HOME", str(tmp_path / "other-home"))
        if released:
            successor = initialize_project(project, adoption="worktree")
            assert successor.workspace_id != workspace_id
            successor_marker = marker.read_bytes()
        else:
            with pytest.raises((InvalidRepositoryStateError, FileNotFoundError)):
                initialize_project(project, adoption="worktree")
    _dispose(workspace_id, token)
    assert not store.parent.exists()
    if released:
        assert marker.read_bytes() == successor_marker
        assert successor.repository.is_dir()
    assert (project / "user").read_text() == "preserved"
