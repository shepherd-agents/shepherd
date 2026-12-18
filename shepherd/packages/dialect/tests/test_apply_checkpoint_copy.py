"""Deterministic copy boundary checks for the native apply fixture."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from support.apply_checkpoint import copy_closed_workspace


def test_closed_workspace_copies_publish_complete_independent_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "template"
    source.mkdir()
    (source / "state.txt").write_text("original")
    first, second = tmp_path / "first", tmp_path / "second"
    original = shutil.copytree

    def copy_before_publish(src: Path, stage: Path) -> Path:
        published = first if stage.name.startswith(".first.") else second
        assert not published.exists()
        return original(src, stage)

    monkeypatch.setattr(shutil, "copytree", copy_before_publish)
    assert copy_closed_workspace(source, first, prefer_clonefile=False).route == "plain"
    assert copy_closed_workspace(source, second, prefer_clonefile=False).route == "plain"
    shutil.rmtree(source)
    (first / "state.txt").write_text("changed")
    assert (first / "state.txt").read_text() == "changed"
    assert (second / "state.txt").read_text() == "original"
    assert not list(tmp_path.glob(".*.staging-*"))


def test_copy_rebinds_only_its_own_known_absolute_alternate(tmp_path: Path) -> None:
    template, clone = tmp_path / "source", tmp_path / "clone"
    relative = Path(".vcscore/world-vectors/substrates/workspace.git/objects/info/alternates")
    original = template / relative
    original.parent.mkdir(parents=True)
    scalar = Path(".vcscore/objects")
    (template / scalar).mkdir()
    original.write_text(str(tmp_path / "foreign") + "\n")
    with pytest.raises(ValueError, match="Unexpected alternate"):
        copy_closed_workspace(template, clone, prefer_clonefile=False)
    assert not clone.exists()
    original.write_text(str((template / scalar).resolve()) + "\n")
    copy_closed_workspace(template, clone, prefer_clonefile=False)
    assert original.read_text().strip() == str((template / scalar).resolve())
    shutil.rmtree(template)
    assert (clone / relative).read_text().strip() == str((clone / scalar).resolve())


def test_interrupted_copy_removes_partial_stage_and_never_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "template"
    source.mkdir()
    destination = tmp_path / "clone"

    def interrupted(src: Path, stage: Path) -> None:
        stage.mkdir()
        (stage / "partial.txt").write_text("partial")
        raise KeyboardInterrupt

    monkeypatch.setattr(shutil, "copytree", interrupted)
    with pytest.raises(KeyboardInterrupt):
        copy_closed_workspace(source, destination, prefer_clonefile=False)
    assert not destination.exists()
    assert not list(tmp_path.glob(".*.staging-*"))


def test_clonefile_failure_cleans_partial_stage_before_plain_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "template"
    source.mkdir()
    (source / "state.txt").write_text("complete")
    destination = tmp_path / "clone"

    def failed_clonefile(argv: list[str], **kwargs: object) -> None:
        stage = Path(argv[-1])
        stage.mkdir()
        (stage / "partial.txt").write_text("partial")
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(subprocess, "run", failed_clonefile)
    assert copy_closed_workspace(source, destination, prefer_clonefile=True).route == "plain-fallback"
    assert (destination / "state.txt").read_text() == "complete"
    assert not (destination / "partial.txt").exists()
    assert not list(tmp_path.glob(".*.staging-*"))
