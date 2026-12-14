# under-test: vcs_core._patch_paths
"""Workspace classification uses an activation-time root and per-call candidate resolution."""

from __future__ import annotations

from pathlib import Path

import pytest
from vcs_core._patch_paths import workspace_relative


def test_workspace_root_must_already_be_resolved(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="resolved"):
        workspace_relative(str(tmp_path / "file"), Path("relative-root"))


def test_candidates_resolve_per_call_and_vcscore_is_excluded_after_resolution(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / ".vcscore" / "objects").mkdir(parents=True)
    root = workspace.resolve()
    outside = tmp_path / "outside"
    outside.mkdir()
    into_source = outside / "into-source"
    into_source.symlink_to(workspace / "src", target_is_directory=True)
    into_store = outside / "into-store"
    into_store.symlink_to(workspace / ".vcscore", target_is_directory=True)

    assert workspace_relative(str(workspace / "src" / "a.py"), root) == "src/a.py"
    assert workspace_relative(str(into_source / "a.py"), root) == "src/a.py"
    assert workspace_relative(str(into_store / "objects"), root) is None
    assert workspace_relative(str(workspace / ".vcscore" / "objects"), root) is None
    assert workspace_relative(str(outside / "plain.txt"), root) is None

    # A link created after activation is still followed: only the root is fixed.
    later = outside / "later"
    later.symlink_to(workspace, target_is_directory=True)
    assert workspace_relative(str(later / "src" / "b.py"), root) == "src/b.py"


def test_nested_workspaces_exclude_only_their_own_control_directory(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    inner = outer / "nested"
    (outer / ".vcscore").mkdir(parents=True)
    (inner / ".vcscore").mkdir(parents=True)
    outer_root, inner_root = outer.resolve(), inner.resolve()

    assert workspace_relative(inner / ".vcscore" / "record", inner_root) is None
    assert workspace_relative(inner / ".vcscore" / "record", outer_root) == "nested/.vcscore/record"
    assert workspace_relative(outer / ".vcscore" / "record", outer_root) is None
    assert workspace_relative(outer / ".vcscore" / "record", inner_root) is None
