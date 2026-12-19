# under-test: vcs_core._patch_manager
"""Capture and host-tree removal raise the advisory bypass themselves."""

from __future__ import annotations

import os
import shutil
from typing import TYPE_CHECKING

import pytest
from vcs_core._patch_manager import PatchManager
from vcs_core.file_images import capture_file_image, remove_host_tree
from vcs_core.runtime_api import trusted_host_file_io

if TYPE_CHECKING:
    from pathlib import Path


def _guard_depth() -> int:
    """Observe the bypass depth through the public guard's own thread-local."""
    return getattr(PatchManager._tls, "depth", 0)


def test_capture_runs_under_the_host_io_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("x = 1\n")
    depths: list[int] = []
    original = os.stat

    def observed(*args, **kwargs):
        depths.append(_guard_depth())
        return original(*args, **kwargs)

    monkeypatch.setattr(os, "stat", observed)
    assert _guard_depth() == 0
    image = capture_file_image(root)
    monkeypatch.undo()
    assert {entry["path"] for entry in image.manifest.entries()} == {".", "pkg", "pkg/mod.py"}
    assert depths
    assert min(depths) >= 1
    assert _guard_depth() == 0


def test_remove_host_tree_runs_guarded_and_refuses_a_link_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tree = tmp_path / "tree"
    (tree / "nested").mkdir(parents=True)
    (tree / "nested" / "file").write_text("x")
    depths: list[int] = []
    original = shutil.rmtree

    def observed(*args, **kwargs):
        depths.append(_guard_depth())
        return original(*args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", observed)
    remove_host_tree(tree)
    assert not tree.exists()
    assert depths == [1]
    remove_host_tree(tree)  # absent roots are already removed
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="link root"):
        remove_host_tree(link)
    assert target.is_dir()


def test_guards_nest_and_unwind(tmp_path: Path) -> None:
    with trusted_host_file_io():
        capture_file_image(tmp_path)
        assert _guard_depth() == 1
    assert _guard_depth() == 0
