# under-test: vcs_core._carrier_storage
"""Managed carrier roots must remain identifiable after rename, crash or replacement."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from vcs_core import ActivationError, InvalidRepositoryStateError
from vcs_core._carrier_storage import (
    carrier_scratch,
    create_carrier_scratch,
    release_carrier_scratch,
    verified_scratch,
)
from vcs_core.runtime_api import VcsCore, initialize_project, resolve_installation


def _install(project: Path):
    project.mkdir()
    (project / "hello").write_bytes(b"selected")
    initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    item = resolve_installation(project)
    assert item is not None
    return item


def test_reopen_and_cleanup_scratch(tmp_path: Path) -> None:
    project = tmp_path / "project"
    item = _install(project)
    root = tmp_path / "scratch"
    target = create_carrier_scratch(item, root)
    assert target.name == f"{item.workspace_id}-{item.attachment.attachment_id}"
    assert target.parent == root
    assert not target.is_relative_to(item.data_home)
    assert create_carrier_scratch(item, root) == target
    neighbor = target.with_name("unrelated")
    neighbor.mkdir()
    (target / "clones").mkdir()
    (target / "clones" / "link").symlink_to(neighbor, target_is_directory=True)
    assert verified_scratch(resolve_installation(project)) == (target,)
    release_carrier_scratch(item)
    assert neighbor.exists()
    assert not target.exists()
    assert verified_scratch(resolve_installation(project)) == ()
    assert create_carrier_scratch(item, root) == target
    release_carrier_scratch(item)


def test_replaced_scratch_and_unknown_neighbor_remain_intact(tmp_path: Path) -> None:
    project = tmp_path / "project"
    item = _install(project)
    scratch = tmp_path / "scratch"
    target = create_carrier_scratch(item, scratch)
    target.rename(tmp_path / "original")
    target.mkdir(mode=0o700)
    marker = target / "unrelated"
    marker.write_text("keep")
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        release_carrier_scratch(item)
    with pytest.raises(InvalidRepositoryStateError, match="replaced"):
        create_carrier_scratch(item, scratch)
    assert marker.read_text() == "keep"


def test_scratch_rejects_overlapping_roots_and_preexisting_occupant(tmp_path: Path) -> None:
    item = _install(tmp_path / "project")
    for path in (item.data_home, item.store_path, item.attachment.project, tmp_path):
        with pytest.raises(InvalidRepositoryStateError, match="overlaps"):
            carrier_scratch(item, path)
    scratch = tmp_path / "scratch"
    unowned = carrier_scratch(item, scratch)
    unowned.mkdir(parents=True)
    with pytest.raises(FileExistsError):
        create_carrier_scratch(item, scratch)
    assert not list(unowned.iterdir())


def test_stale_activation_never_claims_a_session(tmp_path: Path) -> None:
    project = tmp_path / "project"
    installed = _install(project)
    core = VcsCore(os.fspath(project), substrates=[])
    project.rename(tmp_path / "moved")
    project.mkdir()
    with pytest.raises(ActivationError, match="attachment changed"):
        core.activate()
    assert not (installed.store_path / "session.lock").exists()
