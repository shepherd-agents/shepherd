# under-test: vcs_core._workspace_external
"""A real restore must account for every path independently of Git visibility."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from vcs_core import InvalidRepositoryStateError, Store, VcsCore, build_builtin_substrate_context
from vcs_core._workspace_external import git_visibility
from vcs_core.cli import main
from vcs_core.runtime_api import initialize_project, repository_path, restore_installation, workspace_info
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.testing import read_checkpoint, read_materialization_run


def _git(project: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(project), "-c", "user.name=test", "-c", "user.email=test@test", *args],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    ).stdout


def _restore(identifier: str, destination: Path) -> dict[str, object]:
    return restore_installation(identifier, destination, retire_attempt=None, validate=lambda _: None)


def _core(project: Path) -> VcsCore:
    store = Store.open_existing(str(repository_path(project)))
    context = build_builtin_substrate_context(store, workspace=project, config={"backend": "copy"})
    return VcsCore(str(project), store=store, substrates=[MarkerSubstrate(context), FilesystemSubstrate(context)])


def _preview(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _core(project)
    owner.begin_inspection()
    try:
        assert owner.plan_push().total_operations == 0
        assert owner.assess_push().preflight_blockers == ()
    finally:
        owner.end_control()
    with monkeypatch.context() as patch:
        patch.chdir(project)
        for args in [["status"], ["push", "--dry-run"]]:
            result = CliRunner().invoke(main, args)
            assert result.exit_code == 0, result.output
            assert "blocker" not in result.output.lower(), result.output


def _modes(root: Path, paths: set[str]) -> dict[str, int]:
    return {path: stat.S_IMODE((root / path).stat().st_mode) for path in paths}


def _signature(*roots: Path) -> dict[Path, tuple[int, int | None, int, bytes | None]]:
    result = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            info = path.lstat()
            # Git refreshes the shared index's mtime when reading a split index.
            refreshed = path.parent == root / ".git" and path.name.startswith("sharedindex.")
            result[path] = (
                info.st_ino,
                None if refreshed else info.st_mtime_ns,
                info.st_mode,
                path.read_bytes() if stat.S_ISREG(info.st_mode) else None,
            )
    return result


def test_committed_ignored_and_partial_first_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "original"
    project.mkdir()
    _git(project, "init", "-q", "--template=")
    global_ignore = tmp_path / "excludes"
    global_ignore.write_text("*.global\n")
    config = tmp_path / "gitconfig"
    config.write_text(f'[core]\n\texcludesFile = "{global_ignore}"\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    files = {"dir/private.local": 0o600, "dir/plain.global": 0o644, "dir/exec": 0o700, "dir/tool": 0o755}
    (project / "dir").mkdir()
    for name, mode in files.items():
        (project / name).write_bytes(b"same\0binary\r\n")
        (project / name).chmod(mode)
    (project / ".gitignore").write_text("*.local\n")
    (project / "note").write_text("readme")
    _git(project, "add", "-f", "--", ".")
    _git(project, "commit", "-qm", "original")
    (project / "scratch.local").write_text("outside")
    (project / "scratch.global").write_text("outside")
    result = initialize_project(project, adoption="git-head")
    assert result.workspace_id
    selected = set(files) | {".gitignore", "note"}
    assert git_visibility(project, selected)["tracked"] == sorted(selected)
    shutil.rmtree(project)
    dest = tmp_path / "restored"
    receipt = _restore(result.workspace_id, dest)
    assert not (dest / "scratch.local").exists()
    assert not (dest / "scratch.global").exists()
    assert _modes(dest, set(files)) == files
    assert all((dest / name).read_bytes() == b"same\0binary\r\n" for name in files)
    expected = {
        "index_empty": True,
        "tracked": [],
        "untracked": [".gitignore", "dir/exec", "dir/tool", "note"],
        "ignored": ["dir/plain.global", "dir/private.local"],
    }
    assert receipt["git"] == expected
    assert git_visibility(dest, selected) == expected
    assert _core(dest).plan_push().git == expected
    assert not (dest / ".git/index").exists()
    _preview(dest, monkeypatch)
    assert not (dest / ".git/index").exists()
    _git(dest, "add", "--", "note")
    _git(dest, "commit", "-qm", "partial")
    _git(dest, "update-index", "--split-index")
    os.utime(dest / "note", (100, 100))
    index = dest / ".git/index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    shared = {path: path.read_bytes() for path in index.parent.glob("sharedindex.*")}
    assert shared
    after_commit = {
        **expected,
        "index_empty": False,
        "tracked": ["note"],
        "untracked": [".gitignore", "dir/exec", "dir/tool"],
    }
    signature = _signature(dest, result.repository.parent)
    assert git_visibility(dest, selected) == after_commit
    assert _core(dest).plan_push().git == after_commit
    _preview(dest, monkeypatch)
    assert _signature(dest, result.repository.parent) == signature
    assert _modes(dest, set(files)) == files
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    assert {path: path.read_bytes() for path in index.parent.glob("sharedindex.*")} == shared
    unrelated = dest / "dir/unrelated"
    unrelated.write_text("preserve")
    with pytest.raises(RuntimeError, match="unrelated"):
        _core(dest).plan_push()
    assert unrelated.read_text() == "preserve"


def _pad(root: Path, desired: int) -> Path:
    while (remaining := desired - len(os.fsencode(root))) > 0:
        assert remaining >= 2
        root /= "x" * (189 if remaining == 192 else min(190, remaining - 1))
    root.mkdir(parents=True)
    return root


def test_restore_limits_protect_reservation_before_full_zero_delta_render(tmp_path: Path) -> None:
    project = tmp_path / "original"
    project.mkdir()
    (project / "a").write_bytes(b"short")
    relative = Path("d" * 165) / ("e" * 165) / "tail"
    (project / relative).parent.mkdir(parents=True)
    (project / relative).write_bytes(b"long")
    result = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert result.workspace_id
    store = Store.open_existing(str(result.repository))
    previous = read_checkpoint(store._repo)
    shutil.rmtree(project)
    limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    fitting = _pad(tmp_path / "near", limit - len(os.fsencode(relative)) - 14) / "new"
    assert len(os.fsencode(fitting / relative)) < limit
    assert len(os.fsencode((fitting / relative).parent / (".vcscore-materializing-" + "a" * 32))) >= limit
    for parent in [_pad(tmp_path / "long", limit - 245), _pad(tmp_path / "git", limit - 83)]:
        blocked = parent / "new"
        with pytest.raises(InvalidRepositoryStateError, match="limit"):
            _restore(result.workspace_id, blocked)
        assert list(parent.iterdir()) == []
        assert workspace_info(result.workspace_id)["attempt_id"] is None
        assert read_checkpoint(store._repo) == previous
        assert read_materialization_run(store.repo_path) is None
    _restore(result.workspace_id, fitting)
    assert (fitting / "a").read_bytes() == b"short"
    assert (fitting / relative).read_bytes() == b"long"
    assert [p.name for p in (fitting / relative).parent.iterdir()] == ["tail"]
    assert _core(fitting).plan_push().total_operations == 0


def _select(project: Path, changes: dict[str, bytes]) -> VcsCore:
    owner = _core(project)
    owner.activate()
    try:
        child = owner.fork(owner.ground, "new", hints={"isolated": True})
        for name, data in changes.items():
            (owner.overlay_mount_path_for_scope(child) / name).write_bytes(data)
        owner.seal(child)
        owner.select_retained_output(child.name, parent=owner.ground)
    finally:
        owner.deactivate(warn_on_open_scopes=False)
    return _core(project)


def test_restore_unpushed_selection_rechecks_global_ignores_bytes_and_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "before"
    project.mkdir()
    files = {"private": 0o600, "public": 0o644, "tool": 0o700, "exec": 0o755}
    for name, mode in files.items():
        (project / name).write_bytes(b"before")
        (project / name).chmod(mode)
    result = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert result.workspace_id
    owner = _select(project, dict.fromkeys(files, b"after"))
    assert owner.plan_push().total_operations > 0
    assert all((project / name).read_bytes() == b"before" for name in files)
    shutil.rmtree(project)
    unexpected = tmp_path / "after" / "foreign"
    directory = unexpected.parent
    excludes = tmp_path / "ignored"
    excludes.write_text("foreign\nprivate\n")
    config = tmp_path / "gitconfig"
    config.write_text(f'[core]\n\texcludesFile = "{excludes}"\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))

    def stop(*args, **kwargs):
        raise InterruptedError("checkpoint published")

    with monkeypatch.context() as interrupt:
        interrupt.setattr(Store, "_advance_materialized_to", stop)
        with pytest.raises(InterruptedError, match="checkpoint published"):
            _restore(result.workspace_id, directory)
    before = read_checkpoint(owner.store._repo)
    attempt = workspace_info(result.workspace_id)["attempt_id"]
    assert attempt is not None
    assert _modes(directory, set(files)) == files
    unexpected.write_bytes(b"preserve")
    assert _git(directory, "check-ignore", "--", "foreign", "private") == b"foreign\nprivate\n"
    with pytest.raises(InvalidRepositoryStateError, match="foreign"):
        _restore(result.workspace_id, directory)
    assert unexpected.read_bytes() == b"preserve"
    unexpected.unlink()
    private = directory / "private"
    private.write_bytes(b"later")
    with pytest.raises(InvalidRepositoryStateError, match="private"):
        _restore(result.workspace_id, directory)
    assert private.read_bytes() == b"later"
    private.write_bytes(b"after")
    private.chmod(0o644)
    with pytest.raises(InvalidRepositoryStateError, match="private"):
        _restore(result.workspace_id, directory)
    assert stat.S_IMODE(private.stat().st_mode) == 0o644
    assert read_checkpoint(owner.store._repo) == before
    private.chmod(0o600)
    rendered = {name: (directory / name).stat().st_ino for name in files}
    assert _restore(result.workspace_id, directory)["attempt_id"] == attempt
    assert {name: (directory / name).stat().st_ino for name in files} == rendered
    assert _modes(directory, set(files)) == files
    assert all((directory / name).read_bytes() == b"after" for name in files)
    _preview(directory, monkeypatch)


def _stop_after(owner: VcsCore, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.replace

    def stop(source, destination, **kwargs):
        original(source, destination, **kwargs)
        if Path(source).name.startswith(".vcscore-materializing-") and destination == name:
            raise InterruptedError("stopped after first file")

    with monkeypatch.context() as interrupt:
        interrupt.setattr(os, "replace", stop)
        with pytest.raises(InterruptedError, match="first file"):
            owner.push()


def test_preview_and_repair_revalidate_permissions_before_any_other_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    a, b, c = (project / p for p in "abc")
    for path in (a, b, c):
        path.write_bytes(b"original")
        path.chmod(0o644)
    initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    owner = _select(project, dict.fromkeys("abc", b"new"))
    assert owner.plan_push().total_operations > 0
    before = read_checkpoint(owner.store._repo)
    b.chmod(0o600)
    with pytest.raises(InvalidRepositoryStateError, match="permissions"):
        owner.push()
    assert a.read_bytes() == b"original"
    b.chmod(0o644)
    _stop_after(owner, "a", monkeypatch)
    original = a.stat()
    assert a.read_bytes() == b"new"
    run = read_materialization_run(owner.store.repo_path)
    for mode in (0o600, 0o664, 0o1755):
        b.chmod(mode)
        with pytest.raises(InvalidRepositoryStateError, match="permissions"):
            _core(project).recover_materialization(mode="repair")
        assert stat.S_IMODE(b.stat().st_mode) == mode
        assert b.read_bytes() == c.read_bytes() == b"original"
        assert read_checkpoint(owner.store._repo) == before
        assert read_materialization_run(owner.store.repo_path) == run
    b.chmod(0o644)
    _core(project).recover_materialization(mode="repair")
    assert os.path.samestat(a.stat(), original)
    assert a.stat().st_mtime_ns == original.st_mtime_ns
    assert b.read_bytes() == c.read_bytes() == b"new"
    _preview(project, monkeypatch)


@pytest.mark.parametrize("scratch", ["normal", "ignored-before", "arrived-later"])
def test_changed_ignore_rules_never_consume_newly_visible_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".gitignore").write_text("*.log\n")
    later = project / "later"
    later.write_text("old")
    log = project / "save.log"
    _git(project, "init", "-q", "--template=")
    _git(project, "add", "--", ".")
    _git(project, "commit", "-qm", "original")
    if scratch != "arrived-later":
        log.write_text("keep")
    initialize_project(project, adoption="worktree")
    owner = _select(project, {".gitignore": b"*.unrelated\n", "later": b"new"})
    if scratch == "normal":
        owner.push()
        with pytest.raises(RuntimeError, match=r"save\.log"):
            _core(project).plan_push()
    else:
        _stop_after(owner, ".gitignore", monkeypatch)
        if scratch == "arrived-later":
            log.write_text("keep")
        run = read_materialization_run(owner.store.repo_path)
        before = read_checkpoint(owner.store._repo)
        for mode in ("verify", "repair"):
            with pytest.raises(RuntimeError, match=r"save.log.*\.gitignore.*previously ignored"):
                _core(project).recover_materialization(mode=mode)
            assert later.read_text() == "old"
            assert read_checkpoint(owner.store._repo) == before
            assert read_materialization_run(owner.store.repo_path) == run
    assert log.read_text() == "keep"
    log.rename(tmp_path / "parked.log")
    if scratch != "normal":
        _core(project).recover_materialization(mode="repair")
    assert later.read_text() == "new"
    _preview(project, monkeypatch)
