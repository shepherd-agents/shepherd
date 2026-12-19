"""Exercise physical transitions through real CLI processes and managed workspaces."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pygit2
import pytest
from vcs_core import Store
from vcs_core.runtime_api import initialize_project, repository_path
from vcs_core.testing import WORKSPACE_CHECKPOINT_REF, read_materialization_run
from workspace_index_observation import git, inventory, seed_repository

import shepherd as sp

CORE = Path(sys.executable).with_name("vcs-core")
PREFIX = "refs/vcscore/materialization-runs/"
STAGE = ".vcscore-materializing-"
STOP = """
import os, sys
from vcs_core.cli import main
replace = os.replace
def interrupt(src, dst, **kwargs):
    if str(src).startswith(".vcscore-materializing-") and dst == "b":
        if sys.argv[1] == "after":
            replace(src, dst, **kwargs)
        os._exit(73)
    replace(src, dst, **kwargs)
os.replace = interrupt
main(["push"])
"""


@pytest.fixture(autouse=True)
def _isolate_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def _cli(root: Path, *args: str, blocked: bool = False, command: tuple[Path | str, ...] = (CORE,)) -> str:
    result = subprocess.run([*command, *args], cwd=root, check=False, capture_output=True, text=True, timeout=90)
    text = result.stdout + result.stderr
    assert "Traceback" not in text, text
    assert result.returncode == int(blocked), text
    return text


def _refs(root: Path) -> dict[str, str]:
    """Read the coordination refs, including both cursors, protected inputs and decision receipts."""
    repo = pygit2.Repository(repository_path(root))
    return {name: str(repo.references[name].target) for name in repo.references}


def _push(root: Path, count: int) -> None:
    before = inventory(root)
    assert f"Physical writes: {count}" in _cli(root, "status")
    status = json.loads(_cli(root, "push", "--dry-run", "--json"))
    assert not status["blocked"]
    assert status["physical_writes"] == count
    assert inventory(root) == before
    assert f"Physical writes: {count}" in _cli(root, "push")
    if not count:
        assert inventory(root) == before


def _refused(root: Path, *terms: str, command: tuple[Path | str, ...] = (CORE,)) -> None:
    before = inventory(root)
    refs = _refs(root)
    assert read_materialization_run(str(repository_path(root))) is None
    for args in (("status",), ("push", "--dry-run"), ("push",), ("push",), ("push",)):
        diagnostic = _cli(root, *args, blocked=args[0] == "push", command=command)
        assert all(term in diagnostic for term in terms), diagnostic
        assert inventory(root) == before
        assert _refs(root) == refs
        assert read_materialization_run(str(repository_path(root))) is None


def _continue(root: Path) -> None:
    with sp.open(root, backend="copy") as ws:
        ws.edit("keep", "next").select()
    _push(root, 1)
    assert (root / "keep").read_bytes() == b"next"


def _length_root(tmp_path: Path, *, deep: bool) -> tuple[Path, Path]:
    """Use the same short relative path in both carriers and lengthen only the checkout root."""
    limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    relative = Path("z" * 160) / ("y" * 160) / "b"
    project = tmp_path / "project"
    if deep:
        while (left := limit - 20 - len(os.fsencode(project / relative))) > 0:
            project /= "p" * min(180, max(left - 1, 1))
    target = project / relative
    target.parent.mkdir(parents=True)
    assert len(os.fsencode(target)) < limit
    staged = target.with_name(STAGE + "0" * 32)
    assert (len(os.fsencode(staged)) >= limit) is deep
    return project, target


def _entry(directory: Path, leaf: str) -> tuple[int, int, int, bytes]:
    """Observe the exact staged or published inode even when its absolute name exceeds PATH_MAX."""
    parent = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
    try:
        with os.fdopen(os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent), "rb") as stream:
            info = os.fstat(stream.fileno())
            return info.st_ino, info.st_mtime_ns, stat.S_IMODE(info.st_mode), stream.read()
    finally:
        os.close(parent)


@pytest.mark.parametrize("deep", [True, False], ids=["deep", "short"])
@pytest.mark.parametrize("stop", ["before", "after"])
def test_two_replacements_recover_across_path_limits(tmp_path: Path, deep: bool, stop: str) -> None:
    """Stage B by directory descriptor and preserve A on verify, repair and retry."""
    project, target = _length_root(tmp_path, deep=deep)
    first = project / "a"
    for path in (first, target):
        path.write_bytes(b"old")
        path.chmod(0o600)
    (project / "keep").write_text("keep")
    seed_repository(project, split=False)
    original_git = inventory(project / ".git")
    setup = initialize_project(project, adoption="worktree")
    with sp.open(project, backend="copy") as ws:
        ws.edit("a", "first").select()
        ws.edit(target.relative_to(project).as_posix(), "second").select()
    preview = json.loads(_cli(project, "push", "--dry-run", "--json"))
    assert preview["physical_writes"] == 2
    assert [f["action"] for f in preview["files"]] == ["replace", "replace"]
    before = _refs(project)
    receipts = {ref: value for ref, value in before.items() if ref.startswith("refs/vcscore/settlements/")}
    assert len(receipts) == 2
    original_b = _entry(target.parent, target.name)
    process = subprocess.run([sys.executable, "-I", "-c", STOP, stop], cwd=project, check=False, timeout=90)
    assert process.returncode == 73
    ledger = read_materialization_run(str(setup.repository))
    assert ledger is not None
    (unit,) = ledger.planned_unit_ids
    checkpoint = ledger.unit_state[unit]["checkpoint_oid"]
    pins = _refs(project)
    assert any(ref.startswith(PREFIX + ledger.run_id + "/") for ref in pins)
    assert pins[WORKSPACE_CHECKPOINT_REF] == before[WORKSPACE_CHECKPOINT_REF] != checkpoint
    assert pins[Store.MAT_REF] == before[Store.MAT_REF]
    assert first.read_bytes() == b"first"
    saved = first.stat()
    assert target.read_bytes() == (b"old" if stop == "before" else b"second")
    names = [p.name for p in target.parent.iterdir() if p.name != "b"]
    if stop == "before":
        (owned,) = names
        assert owned.startswith(STAGE)
        published = _entry(target.parent, owned)
        assert published[2:] == (0o600, b"second")
        for _ in range(2):
            message = _cli(project, "recover-materialization", "--mode", "verify", blocked=True)
            assert "physically incomplete" in message
            assert read_materialization_run(str(setup.repository)) == ledger
            assert _refs(project) == pins
            assert sorted(p.name for p in target.parent.iterdir()) == sorted(["b", owned])
            assert _entry(target.parent, target.name) == original_b
            assert _entry(target.parent, owned) == published
        mode = "repair"
    else:
        assert names == []
        published = _entry(target.parent, target.name)
        mode = "verify"
    assert "completed" in _cli(project, "recover-materialization", "--mode", mode)
    for retry in ("verify", "repair"):
        assert "No materialization" in _cli(project, "recover-materialization", "--mode", retry)
    assert read_materialization_run(str(setup.repository)) is None
    completed = _refs(project)
    assert completed[WORKSPACE_CHECKPOINT_REF] == checkpoint
    assert completed[Store.MAT_REF] == ledger.scalar_target_oid
    assert not any(ref.startswith(PREFIX + ledger.run_id + "/") for ref in completed)
    assert not (setup.repository / "materialization-runs" / ledger.run_id).exists()
    assert {ref: value for ref, value in completed.items() if ref.startswith("refs/vcscore/settlements/")} == receipts
    assert _entry(target.parent, target.name) == published
    assert published[2:] == (0o600, b"second")
    assert list(target.parent.iterdir()) == [target]
    assert first.read_bytes() == b"first"
    assert os.path.samestat(saved, first.stat())
    assert first.stat().st_mtime_ns == saved.st_mtime_ns
    for path in (first, target):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    _push(project, 0)
    _continue(project)
    final_git = inventory(project / ".git")
    assert all(final_git[path] == entry for path, entry in original_git.items())


def _rename(root: Path, old: str, new: str | None, *, extra: str | None = None, changed: bool = False) -> None:
    """Select one child with an optional second independent change before touching the checkout."""
    with sp.open(root, backend="copy") as ws:
        mg = ws.mg
        child = mg.fork(mg.ground, "resolve" if new == "distinct" else "transition", hints={"isolated": True})
        layer = mg.overlay_mount_path_for_scope(child)
        if extra:
            (layer / "a").write_text(extra)
        if new is None:
            (layer / old).unlink()
        else:
            (layer / old).rename(layer / new)
            if changed:
                (layer / new).write_text("replaced")
        mg.seal(child)
        mg.select_retained_output(child.name, parent=mg.ground)


@pytest.mark.parametrize("transition", ["adopt-absent", "delete", "rename"])
def test_verified_absence_survives_fresh_processes(tmp_path: Path, transition: str) -> None:
    """A verified removal remains absent without hiding unrelated drift or a recreated source."""
    old = tmp_path / "old"
    keep = tmp_path / "keep"
    old.write_text("original")
    keep.write_text("preserved")
    unrelated = tmp_path / "unrelated"
    unrelated.write_text("preserved")
    seed_repository(tmp_path, split=False)
    expected = inventory(tmp_path / ".git")
    if transition == "adopt-absent":
        old.unlink()
    initialize_project(tmp_path, adoption="worktree")
    if transition != "adopt-absent":
        rename = transition == "rename"
        _rename(tmp_path, "old", "renamed" if rename else None)
        _push(tmp_path, 2 if rename else 1)
    assert not old.exists()
    if transition == "rename":
        assert (tmp_path / "renamed").read_text() == "original"
    _push(tmp_path, 0)
    _push(tmp_path, 0)
    with sp.open(tmp_path, backend="copy") as ws:
        ws.edit("keep", "next").select()
    old.write_text("outside")
    _refused(tmp_path, "old")
    old.unlink()
    if transition == "adopt-absent":
        unrelated.unlink()
        _refused(tmp_path, "unrelated")
        unrelated.write_text("preserved")
        current = inventory(tmp_path / ".git")
        assert all(current[path] == entry for path, entry in expected.items())
        git(tmp_path, "add", "--update", "--", "old")
        _refused(tmp_path, "old", "git-index-dirty")
        git(tmp_path, "restore", "--staged", "--", "old")
        expected = inventory(tmp_path / ".git")
    _push(tmp_path, 1)
    assert keep.read_text() == "next"
    assert not old.exists()
    final_git = inventory(tmp_path / ".git")
    assert all(final_git[path] == entry for path, entry in expected.items())


@pytest.mark.parametrize("transition", ["same", "changed", "parent"])
def test_unrepresentable_rename_never_alternates(tmp_path: Path, transition: str) -> None:
    """Check both spellings and the independent edit across refused or successful retries."""
    source = "data/item" if transition == "parent" else "data"
    target = "Data/item" if transition == "parent" else "Data"
    (tmp_path / source).parent.mkdir(exist_ok=True)
    (tmp_path / source).write_text("original")
    (tmp_path / "a").write_text("independent")
    (tmp_path / "keep").write_text("keep")
    aliases = (tmp_path / target).exists()
    seed_repository(tmp_path, split=False)
    initialize_project(tmp_path, adoption="worktree")
    _rename(tmp_path, "data", "Data", extra="changed", changed=transition == "changed")
    if aliases:
        _refused(tmp_path, "ambiguous", "data", "Data", "distinct")
        assert (tmp_path / source).read_text() == "original"
        assert (tmp_path / "a").read_text() == "independent"
        _rename(tmp_path, "Data", "distinct")
        target = target.replace("Data", "distinct")
    _push(tmp_path, 3)
    assert not (tmp_path / source).exists()
    assert (tmp_path / target).read_text() == ("replaced" if transition == "changed" else "original")
    assert (tmp_path / "a").read_text() == "changed"
    _push(tmp_path, 0)
    _push(tmp_path, 0)
    _continue(tmp_path)


@pytest.mark.parametrize("occupant", ["same", "different"])
def test_ignored_alias_preserves_the_occupant(tmp_path: Path, occupant: str) -> None:
    """The public editor must not confuse an ignored alias with an exact local match."""
    (tmp_path / ".gitignore").write_text("[Dd]ata\n")
    (tmp_path / "keep").write_text("keep")
    ignored = tmp_path / "Data"
    ignored.write_text(occupant)
    target = tmp_path / "data"
    aliases = target.exists()
    seed_repository(tmp_path, split=False)
    initialize_project(tmp_path, adoption="worktree")
    before = ignored.stat()
    with sp.open(tmp_path, backend="copy") as ws:
        ws.edit("data", "same").select()
    if aliases:
        _refused(tmp_path, "ambiguous", "Data", "data", "distinct")
        assert ignored.read_text() == occupant
        parked = tmp_path / "parked"
        parked.mkdir()
        ignored.rename(parked / ignored.name)
        ignored = parked / ignored.name
    _push(tmp_path, 1)
    assert ignored.read_text() == occupant
    assert os.path.samestat(before, ignored.stat())
    assert before.st_mtime_ns == ignored.stat().st_mtime_ns
    assert target.read_text() == "same"
    saved = target.stat()
    with sp.open(tmp_path, backend="copy") as ws:
        ws.edit("data", sp.FROM_CHECKOUT).select()
    _push(tmp_path, 0)
    _push(tmp_path, 0)
    assert os.path.samestat(saved, target.stat())
    assert saved.st_mtime_ns == target.stat().st_mtime_ns
    _continue(tmp_path)


# A carrier on this host cannot itself create an overlong component. Read the selected
# input from a real Git tree containing one such name, without rebinding the user's world.
INFEASIBLE = """
import sys
from dataclasses import replace
from vcs_core import VcsCore
from vcs_core.cli import main
tree, *args = sys.argv[1:]
original = VcsCore._selected_workspace_tree
def load(self):
    return replace(original(self), tree_oid=tree)
VcsCore._selected_workspace_tree = load
main(args)
"""


def test_unrepresentable_component_prevents_first_replacement(tmp_path: Path) -> None:
    """Reject the whole checkout when a second destination exceeds the actual volume limit."""
    limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    unreachable = "z" * (limit + 1)
    for path in ("a", "b"):
        (tmp_path / path).write_text("initial")
    seed_repository(tmp_path, split=False)
    initialize_project(tmp_path, adoption="worktree")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.edit("a", "changed").select()
        selected = ws.mg._selected_workspace_tree()
        assert selected is not None
        tree = selected.repo.TreeBuilder(selected.repo[selected.tree_oid])
        tree.insert(unreachable, selected.repo.create_blob(b"second"), pygit2.GIT_FILEMODE_BLOB)
        tree_id = str(tree.write())
    _refused(tmp_path, f"{limit}-byte", "limit", unreachable, command=(sys.executable, "-I", "-c", INFEASIBLE, tree_id))
    _push(tmp_path, 1)
    assert (tmp_path / "a").read_text() == "changed"
    assert (tmp_path / "b").read_text() == "initial"
