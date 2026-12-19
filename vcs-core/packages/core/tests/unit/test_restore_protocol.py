# under-test: vcs_core._restore_protocol
"""Exercise restore boundaries through actual installations and file writes."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from vcs_core import _restore_protocol as protocol
from vcs_core.runtime_api import initialize_project, repository_path, restore_installation, workspace_info


def _new(tmp_path: Path) -> str:
    project = tmp_path / "before"
    project.mkdir()
    (project / "note").write_bytes(b"saved\r\n")
    (project / "note").chmod(0o600)
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert setup.workspace_id
    shutil.rmtree(project)
    return setup.workspace_id


def _resume(identifier: str, dest: Path) -> dict[str, object]:
    return restore_installation(identifier, dest, retire_attempt=None, validate=lambda _: None)


def _retire(identifier: str, attempt: str) -> dict[str, object]:
    return restore_installation(identifier, None, retire_attempt=attempt, validate=lambda _: None)


def _stop(identifier: str, dest: Path, at: str) -> str:

    result = subprocess.run(
        [sys.executable, "-I", Path(__file__).with_name("restore_interruption.py"), identifier, dest, at],
        check=False,
        timeout=60,
    )
    assert result.returncode == 72
    attempt = workspace_info(identifier)["attempt_id"]
    assert isinstance(attempt, str)
    return attempt


@pytest.mark.parametrize("at", ["intent", "move", "reserved", "grant", "checkpoint", "locator", "cleanup"])
def test_resume_exact_attempt_after_exit(tmp_path: Path, at: str) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, at)
    if dest.exists():
        with pytest.raises(RuntimeError):
            repository_path(dest)
    result = _resume(key, dest)
    assert result["attempt_id"] == attempt
    note = dest / "note"
    st = note.stat()
    assert st.st_mode & 0o777 == 0o600
    assert note.read_bytes() == b"saved\r\n"
    assert _resume(key, dest) == result
    assert st.st_ino == note.stat().st_ino
    assert workspace_info(key)["state"] == "attached"
    with pytest.raises(RuntimeError):
        _retire(key, attempt)


@pytest.mark.parametrize("at", ["intent", "move"])
@pytest.mark.parametrize("managed", [False, True])
def test_unused_retirement_does_not_touch_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str, managed: bool
) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, at)
    dest.mkdir()
    occupant = dest / "mine"
    occupant.write_bytes(b"occupant")
    if managed:
        with monkeypatch.context() as child:
            child.setenv("VCS_CORE_HOME", str(tmp_path / "second"))
            initialize_project(dest, adoption="worktree", require_git=True, init_git=True)
    identity = {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in dest.rglob("*")}
    receipt = _retire(key, attempt)
    assert receipt["reason"] == "unused"
    assert _retire(key, attempt) == receipt
    assert identity == {p: (p.stat().st_ino, p.stat().st_mtime_ns) for p in dest.rglob("*")}
    assert occupant.read_bytes() == b"occupant"
    assert _resume(key, tmp_path / "next")["disposition"] == "published"
    assert _retire(key, attempt) == receipt


@pytest.mark.parametrize("at", ["reserved", "grant", "checkpoint", "locator"])
def test_lost_reservation_retirement_and_later_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, at)
    with pytest.raises(RuntimeError):
        _retire(key, attempt)
    parked = tmp_path / "parked"
    dest.rename(parked)
    assert workspace_info(key)["restore"]["eligible_reason"] == "lost"
    dest.mkdir()
    with pytest.raises(RuntimeError):
        _retire(key, attempt)
    dest.rmdir()

    def fail_finish(*args: object) -> None:
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(protocol, "_finish", fail_finish)
        with pytest.raises(InterruptedError):
            _retire(key, attempt)
    receipt = _retire(key, attempt)
    assert receipt["reason"] == "lost"
    parked.rename(dest)
    with pytest.raises(RuntimeError):
        repository_path(dest)
    next_dest = tmp_path / "next"
    successor = _stop(key, next_dest, "grant")
    assert successor != attempt
    assert _retire(key, attempt) == receipt
    assert workspace_info(key)["attempt_id"] == successor
    assert _resume(key, next_dest)["attempt_id"] == successor
    assert _retire(key, attempt) == receipt
    assert (next_dest / "note").read_bytes() == b"saved\r\n"


@pytest.mark.parametrize("at", ["reserved", "grant"])
def test_returned_staging_depends_on_render_grant(tmp_path: Path, at: str) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, at)
    staging = tmp_path / (".vcs-core-restore-" + attempt)
    dest.rename(staging)
    if at == "reserved":
        assert _retire(key, attempt)["reason"] == "unused"
        assert not staging.exists()
    else:
        with pytest.raises(RuntimeError):
            _retire(key, attempt)
        staging.rename(dest)
        assert _resume(key, dest)["disposition"] == "published"


def test_lost_move_reply_and_returned_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    original = protocol.rename_exclusive

    def moved(source: Path, target: Path) -> None:
        original(source, target)
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(protocol, "rename_exclusive", moved)
        with pytest.raises(InterruptedError):
            _resume(key, dest)
    attempt = str(workspace_info(key)["attempt_id"])
    with pytest.raises(RuntimeError):
        _retire(key, attempt)
    dest.rename(tmp_path / "elsewhere")
    with pytest.raises(RuntimeError):
        _retire(key, attempt)
    (tmp_path / "elsewhere").rename(dest)
    result = _resume(key, dest)
    assert result["attempt_id"] == attempt


def test_unexpected_file_blocks_publication_after_checkpoint(tmp_path: Path) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, "checkpoint")
    before = (dest / "note").stat()
    (dest / "unexpected").write_text("later")
    with pytest.raises(RuntimeError, match="Unexpected"):
        _resume(key, dest)
    assert (dest / "unexpected").read_text() == "later"
    assert (dest / "note").stat().st_ino == before.st_ino
    assert workspace_info(key)["attempt_id"] == attempt
    (dest / "unexpected").unlink()
    assert _resume(key, dest)["attempt_id"] == attempt


@pytest.mark.parametrize("managed", [True, False])
def test_resume_rechecks_all_ancestors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool) -> None:
    key = _new(tmp_path)
    parent = tmp_path / "parent"
    parent.mkdir()
    dest = parent / "after"
    attempt = _stop(key, dest, "intent")
    with monkeypatch.context() as child:
        child.setenv("VCS_CORE_HOME", str(tmp_path / "second"))
        initialize_project(parent, adoption=None, require_git=managed, init_git=managed)
    with pytest.raises(RuntimeError, match="outside"):
        _resume(key, dest)
    assert not dest.exists()
    assert _retire(key, attempt)["reason"] == "unused"


@pytest.mark.parametrize("at", ["move", "grant", "checkpoint"])
def test_changed_git_administration_preserved(tmp_path: Path, at: str) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, at)
    root = tmp_path / (".vcs-core-restore-" + attempt) if at == "move" else dest
    exclude = root / ".git/info/exclude"
    exclude.parent.mkdir()
    exclude.write_bytes(b"/note\n")
    with pytest.raises(RuntimeError, match="Git administration"):
        _resume(key, dest)
    with pytest.raises(RuntimeError):
        _retire(key, attempt)
    assert exclude.read_bytes() == b"/note\n"
    exclude.unlink()
    exclude.parent.rmdir()
    assert _resume(key, dest)["disposition"] == "published"


def test_parent_init_refuses_staging_until_verified_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = _new(tmp_path)
    parent = tmp_path / "parent"
    parent.mkdir()
    attempt = _stop(key, parent / "after", "move")
    with pytest.raises(RuntimeError, match="pending restore"):
        initialize_project(parent, adoption=None)
    assert not (parent / ".vcscore").exists()
    original = Path.unlink

    def interrupted(path: Path, *, missing_ok: bool = False) -> None:
        original(path, missing_ok=missing_ok)
        if path.is_relative_to(parent):
            raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupted)
        with pytest.raises(InterruptedError):
            _retire(key, attempt)
    assert _retire(key, attempt)["reason"] == "unused"
    assert not list(parent.iterdir())
    assert initialize_project(parent, adoption=None).created


@pytest.mark.parametrize("name", ["before", "BEFORE"])
def test_restore_requires_a_new_checkout_name(tmp_path: Path, name: str) -> None:
    key = _new(tmp_path)
    with pytest.raises(RuntimeError, match="former checkout"):
        _resume(key, tmp_path / name)
    assert workspace_info(key)["attempt_id"] is None


def test_missing_file_attempt_after_render_refuses_repeat_write(tmp_path: Path) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, "files")
    (dest / "note").unlink()
    private = Path(str(workspace_info(key)["store_path"]))
    records = list((private / "materialization-runs" / attempt).glob("file-*.json"))
    assert len(records) == 1
    records[0].unlink()
    with pytest.raises(RuntimeError, match="Missing file-attempt"):
        _resume(key, dest)
    assert not (dest / "note").exists()


@pytest.mark.parametrize("occupied", [False, True])
def test_published_then_lost_is_history_only(tmp_path: Path, occupied: bool) -> None:
    key = _new(tmp_path)
    dest = tmp_path / "after"
    attempt = _stop(key, dest, "cleanup")
    dest.rename(tmp_path / "moved")
    if occupied:
        dest.mkdir()
    with pytest.raises(RuntimeError, match=r"[Pp]ublished"):
        _resume(key, dest)
    with pytest.raises(RuntimeError):
        _retire(key, attempt)
    if occupied:
        assert not list(dest.iterdir())
    else:
        assert workspace_info(key)["state"] == "detached"
        assert _resume(key, tmp_path / "different")["disposition"] == "published"


@pytest.mark.parametrize(
    "case",
    ["missing-world", "uncovered", "unknown", "long", "empty-create", "failed-delete", "dropped-left", "dropped-right"],
)
def test_selection_and_coverage_before_reservation(tmp_path: Path, case: str) -> None:
    import pygit2
    from vcs_core.store import Store

    project = tmp_path / "project"
    project.mkdir()
    (project / "note").write_bytes(b"first")
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert setup.workspace_id
    store = Store.open_existing(str(setup.repository))
    if case == "missing-world":
        worlds = pygit2.Repository(str(setup.repository / "world-vectors" / "worlds.git"))
        worlds.references[Store.GROUND_REF].delete()
    elif case in {"empty-create", "failed-delete"}:
        store._emit_effect_to_ref(
            store.GROUND_REF,
            scope_name="ground",
            effect_type="FileCreate" if case == "empty-create" else "FileDelete",
            metadata={
                "path": "lost.txt" if case == "empty-create" else "note",
                "materializer_key": "builtin:filesystem",
            },
            substrate="filesystem",
        )
    elif case.startswith("dropped-"):
        repo = store._repo

        def emit(effect: str, substrate: str) -> pygit2.Oid:
            store._emit_effect_to_ref(
                store.GROUND_REF, scope_name="ground", effect_type=effect, metadata={}, substrate=substrate
            )
            return repo.references[store.GROUND_REF].target

        base = repo.references[store.GROUND_REF].target
        before = emit("Marker", "marker")
        repo.references[store.MAT_REF].set_target(before)
        merge = emit("ScopeMerge", "vcscore")
        repo.references[store.GROUND_REF].set_target(base)
        store._emit_effect_to_ref(
            store.GROUND_REF,
            scope_name="ground",
            effect_type="FileCreate",
            substrate="filesystem",
            metadata={"path": "lost.txt", "materializer_key": "builtin:filesystem"},
            workspace_changes=[("lost.txt", b"pending")],
        )
        side = emit("Marker", "marker")
        parents = [before, side] if case == "dropped-left" else [side, before]
        sig = pygit2.Signature("Example", "test@example.invalid")
        oid = repo.create_commit(None, sig, sig, "merge", repo[merge].tree.id, parents)
        repo.references[store.GROUND_REF].set_target(oid)
    elif case == "uncovered":
        store._emit_effect_to_ref(
            store.GROUND_REF,
            scope_name="ground",
            effect_type="FileCreate",
            metadata={"path": "lost.txt", "materializer_key": "builtin:filesystem"},
            workspace_changes=[("lost.txt", b"uncovered")],
            substrate="filesystem",
        )
    else:
        for index in range(504 if case == "long" else 1):
            store._emit_effect_to_ref(
                store.GROUND_REF,
                scope_name="ground",
                effect_type="Marker" if case == "long" else "UnexpectedType",
                metadata={"index": index},
                substrate="marker",
            )
    if case != "long":
        for args in [["push", "--dry-run", "--json"], ["push"]]:
            result = subprocess.run(
                [Path(sys.executable).with_name("vcs-core"), *args],
                cwd=project,
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode != 0, result
            assert "Traceback" not in result.stderr, result
        assert not (project / "lost.txt").exists()
    before = {key: str(store._repo.references[key].target) for key in store._repo.references}
    shutil.rmtree(project)
    target = tmp_path / "after"
    if case == "long":
        assert _resume(setup.workspace_id, target)["disposition"] == "published"
        assert (target / "note").read_bytes() == b"first"
        assert not store.walk_pending()
    else:
        with pytest.raises(RuntimeError):
            _resume(setup.workspace_id, target)
        assert not target.exists()
        assert workspace_info(setup.workspace_id)["attempt_id"] is None
        assert before == {key: str(store._repo.references[key].target) for key in store._repo.references}


@pytest.mark.parametrize("damage", ["conflict", "noncanonical", "extra", "wrong-id"])
def test_terminal_evidence_is_exact(tmp_path: Path, damage: str) -> None:
    import json

    from vcs_core.store import Store

    key = _new(tmp_path)
    attempt = _stop(key, tmp_path / "after", "intent")
    receipt = _retire(key, attempt)
    assert _retire(key, attempt) == receipt
    repo = Store.open_existing(str(workspace_info(key)["store_path"]))._repo
    ref = repo.references[protocol._outcome_ref(attempt)]
    raw = repo[ref.target].data
    row = json.loads(raw)
    if damage == "extra":
        row["force"] = True
    elif damage == "conflict":
        row["disposition"] = "published"
    elif damage == "wrong-id":
        row["workspace_id"] = "ws-" + "0" * 32
    corrupted = b" " + raw if damage == "noncanonical" else json.dumps(row, separators=(",", ":")).encode()
    ref.set_target(repo.create_blob(corrupted))
    with pytest.raises((RuntimeError, ValueError)):
        _retire(key, attempt)
    assert repo[ref.target].data == corrupted
    assert workspace_info(key)["state"] == "detached"


def test_fresh_git_allows_portable_core_flags_and_refuses_hooks_or_extra_keys(tmp_path: Path) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", "--template=", "--initial-branch=main"],
        cwd=root,
        check=True,
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )
    config = root / ".git" / "config"
    config.write_bytes(
        b"[core]\n"
        b"\trepositoryformatversion = 0\n"
        b"\tfilemode = false\n"
        b"\tbare = false\n"
        b"\tlogallrefupdates = true\n"
        b"\tsymlinks = false\n"
    )
    workspace_id = "ws-" + "a" * 32
    assert protocol.fresh_git(root, workspace_id, staged=True)

    for extra in (b"\tfsmonitor = true\n", b"\texcludesfile = /tmp/x\n", b"[hooks]\n\tpost-checkout = true\n"):
        config.write_bytes(b"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n" + extra)
        with pytest.raises(RuntimeError, match="Unexpected restore Git configuration"):
            protocol.fresh_git(root, workspace_id, staged=True)
