"""Keep private history out of Git and preserve it across checkout replacement."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from vcs_core import InvalidRepositoryStateError
from vcs_core.runtime_api import Store, initialize_project, repository_path, workspace_info, workspace_list

import shepherd as sp


@pytest.fixture(autouse=True)
def _generated_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use only fixture-local Git state, even on a host with custom hooks and ignores."""
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    monkeypatch.setenv("LC_ALL", "C")


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result.stdout


def _repo(root: Path) -> None:
    root.mkdir()
    _git(root, "init", "-q", "--template=", "-b", "initial")


def _commit(root: Path) -> None:
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "fixture")


def _adopt(project: Path) -> str:
    setup = initialize_project(project, adoption="worktree", require_git=True)
    assert setup.created
    assert setup.workspace_id
    assert setup.repository.is_relative_to(Path(os.environ["VCS_CORE_HOME"]).resolve())
    assert not (project / ".vcscore").exists()
    return setup.workspace_id


def _inventory(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        for path in root.rglob("*")
    }


def _visibility(root: Path) -> dict[str, str]:
    return {
        "status": _git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored", "-z"),
        "refs": _git(root, "for-each-ref"),
        "tree": _git(root, "write-tree"),
        "add": _git(root, "add", "--dry-run", "."),
        **{flags: _git(root, "clean", flags) for flags in ("-nd", "-ndX", "-ndx", "-nffdx")},
    }


def _tree(root: Path, revision: str) -> dict[str, str]:
    paths = _git(root, "ls-tree", "-r", "--name-only", revision).splitlines()
    return {path: _git(root, "show", f"{revision}:{path}") for path in paths}


@pytest.mark.parametrize("committed", [False, True], ids=["unborn", "committed"])
def test_git_sees_only_project_files(tmp_path: Path, committed: bool) -> None:
    """Compare ordinary Git operations before adoption and with a retained private proposal."""
    project = tmp_path / "project"
    _repo(project)
    baseline = {".gitignore": "ignored.txt\n", "tracked.txt": "original\n"}
    for name, content in baseline.items():
        (project / name).write_text(content)
    if committed:
        _commit(project)
    ordinary = {**baseline, "tracked.txt": "modified\n", "draft.txt": "draft\n"}
    ignored = {"ignored.txt": "generated\n"}
    for name, content in (ordinary | ignored).items():
        (project / name).write_text(content)

    before = _visibility(project)
    assert "draft.txt" in before["add"]
    assert "ignored.txt" in before["-ndX"]
    for flags in ("-nd", "-ndx", "-nffdx"):
        assert "draft.txt" in before[flags]
    for flags in ("-ndx", "-nffdx"):
        assert "ignored.txt" in before[flags]
    identifier = _adopt(project)
    store = Store.open_existing(str(repository_path(project)))
    (effect,) = store.filter_effects(effect_type="WorkspaceBaselineAdopt", substrate="filesystem")
    assert {path for path, _, _ in store.list_workspace_files(effect.oid)} == ordinary.keys()
    assert _visibility(project) == before
    with sp.open(project, backend="copy") as ws:
        assert ws.ref.id == identifier
        for name, content in ordinary.items():
            assert ws.read_text(name) == content
        pending = ws.edit("private-only.txt", "pending bytes")
        assert pending.changed_paths == ("private-only.txt",)
        assert pending.read_text("private-only.txt") == "pending bytes"
        run = pending.run_ref
    assert _visibility(project) == before
    assert {p.name: p.read_text() for p in project.iterdir() if p.name != ".git"} == ordinary | ignored
    if not committed:
        return  # Git cannot create a stash without an initial commit.

    # Exercise Git's all-files stash and transfer every ref, including refs/stash,
    # through a local bundle. Inspect the three separate stash trees on both sides.
    _git(project, "stash", "push", "--all", "-m", "generated")
    bundle = tmp_path / "history.bundle"
    _git(project, "bundle", "create", str(bundle), "--all")
    mirror = tmp_path / "mirror.git"
    _git(tmp_path, "clone", "--mirror", str(bundle), str(mirror))
    assert set(_git(project, "for-each-ref", "--format=%(refname)").splitlines()) == {
        "refs/heads/initial",
        "refs/stash",
    }
    assert _git(mirror, "for-each-ref") == _git(project, "for-each-ref")
    for root in (project, mirror):
        assert _tree(root, "HEAD") == baseline
        assert _tree(root, "refs/stash") == {**baseline, "tracked.txt": "modified\n"}
        assert _tree(root, "refs/stash^2") == baseline
        assert _tree(root, "refs/stash^3") == {"draft.txt": "draft\n", **ignored}
    _git(project, "stash", "apply")
    assert {p.name: p.read_text() for p in project.iterdir() if p.name != ".git"} == ordinary | ignored
    with sp.open(project, activate=False) as ws:
        assert ws.runs[run].read_text("private-only.txt") == "pending bytes"


@pytest.mark.parametrize("removal", ["remove", "prune"])
def test_four_histories_survive_worktree_slot_reuse(tmp_path: Path, removal: str) -> None:
    """Two prefixes in each of two worktrees keep independently addressable stores."""
    main = tmp_path / "main"
    linked = tmp_path / "linked"
    prefixes = ("client", "server")
    _repo(main)
    for prefix in prefixes:
        (main / prefix).mkdir()
        (main / prefix / "note").write_text(f"main/{prefix}")
    _commit(main)
    _git(main, "worktree", "add", "--detach", str(linked))
    for prefix in prefixes:
        (linked / prefix / "note").write_text(f"linked/{prefix}")
    _commit(linked)
    admin = Path(_git(linked, "rev-parse", "--absolute-git-dir").strip())
    projects = [tree / prefix for tree in (main, linked) for prefix in prefixes]
    identities = {project: _adopt(project) for project in projects}
    assert len(set(identities.values())) == 4
    stores = {project: repository_path(project) for project in projects}
    assert len(set(stores.values())) == 4
    snapshots = {project: _inventory(store) for project, store in stores.items()}

    def verify_histories() -> None:
        assert {row["workspace_id"] for row in workspace_list()} == set(identities.values())
        for project, identifier in identities.items():
            assert workspace_info(identifier)["store_path"] == str(stores[project])
            assert _inventory(stores[project]) == snapshots[project]
            store = Store.open_existing(str(stores[project]))
            expected = project.relative_to(tmp_path).as_posix()
            assert store.read_workspace_file(store.GROUND_REF, "note") == expected.encode()

    _git(main, "switch", "-qc", "alternate")
    for project in projects:
        assert repository_path(project) == stores[project]
    moved = tmp_path / "moved"
    _git(main, "worktree", "move", str(linked), str(moved))
    assert Path(_git(moved, "rev-parse", "--absolute-git-dir").strip()) == admin
    for prefix in prefixes:
        with pytest.raises(InvalidRepositoryStateError, match=r"moved|replaced"):
            repository_path(moved / prefix)
        with pytest.raises(InvalidRepositoryStateError, match=r"moved|replaced"):
            _adopt(moved / prefix)
    verify_histories()
    _git(main, "worktree", "move", str(moved), str(linked))
    for project in projects:
        assert repository_path(project) == stores[project]

    if removal == "remove":
        _git(main, "worktree", "remove", str(linked))
    else:
        linked.rename(tmp_path / "lost")
        _git(main, "worktree", "prune", "--expire=now")
    assert not admin.exists()
    verify_histories()
    _git(main, "worktree", "add", "--detach", str(linked))
    assert Path(_git(linked, "rev-parse", "--absolute-git-dir").strip()) == admin
    for prefix in prefixes:
        project = linked / prefix
        assert (project / "note").read_text() == f"main/{prefix}"
        with pytest.raises(InvalidRepositoryStateError, match=identities[project]) as missing:
            repository_path(project)
        assert "--fresh-after" not in str(missing.value)
        assert "new unused directory" in str(missing.value)
        with pytest.raises(InvalidRepositoryStateError, match=identities[project]):
            _adopt(project)
        assert repository_path(main / prefix) == stores[main / prefix]
    verify_histories()


def test_copy_rename_clone_and_nested_git_never_inherit_history(tmp_path: Path) -> None:
    """Copied locators lack authority and new Git roots need explicit setup."""
    original = tmp_path / "original"
    _repo(original)
    (original / "note").write_text("outer")
    _commit(original)
    first = _adopt(original)
    store = repository_path(original)
    snapshot = _inventory(store)
    copied = tmp_path / "copied"
    shutil.copytree(original, copied)
    renamed = original.rename(tmp_path / "renamed")
    for path in (copied, renamed):
        with pytest.raises(InvalidRepositoryStateError, match=r"moved|replaced"):
            repository_path(path)
        with pytest.raises(InvalidRepositoryStateError, match=r"moved|replaced"):
            _adopt(path)
    renamed.rename(original)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--no-local", str(original), str(clone))
    inner = original / "inner"
    _repo(inner)
    (inner / "note").write_text("inner")
    for path in (clone, inner):
        with pytest.raises(FileNotFoundError, match="Uninitialized"):
            repository_path(path)
    assert len({first, _adopt(clone), _adopt(inner)}) == 3
    assert repository_path(original) == store
    assert _inventory(store) == snapshot


def test_later_git_init_cannot_convert_a_standalone_store(tmp_path: Path) -> None:
    """Refuse both automatic reuse and reinitialization when Git appears later."""
    project = tmp_path / "standalone"
    project.mkdir()
    (project / "note").write_text("retained")
    setup = initialize_project(project, adoption="worktree")
    assert setup.workspace_id is None
    assert setup.repository == project / ".vcscore"
    snapshot = _inventory(setup.repository)
    _git(project, "init", "-q", "--template=")
    with pytest.raises(InvalidRepositoryStateError, match=r"existing \.vcscore"):
        repository_path(project)
    with pytest.raises(InvalidRepositoryStateError, match=r"existing \.vcscore"):
        _adopt(project)
    assert not list(workspace_list())
    assert _inventory(setup.repository) == snapshot
