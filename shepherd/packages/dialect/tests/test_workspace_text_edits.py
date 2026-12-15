"""Portable edit acceptance through the public workspace and the real retained-run driver."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import shepherd as sp

from shepherd_dialect.host_bootstrap import initialize_workspace
from shepherd_dialect.workspace_control import WorkspaceControlError, get_run_args
from shepherd_dialect.workspace_control.agent_spec import writer_spec
from shepherd_dialect.workspace_control.ledger_contracts import RUN_LEDGER_BINDING
from shepherd_dialect.workspace_control.text_edits import MAX_TEXT_BYTES, TextEdit, prepare_text, staging_path

if TYPE_CHECKING:
    from pathlib import Path


def _init(root: Path) -> None:
    root.mkdir(exist_ok=True)
    (root / "driver.py").write_bytes(b"# initial\n")
    (root / "README.md").write_bytes(b"original\n")
    initialize_workspace(root, adopt="worktree")


def _check_released(ws: sp.ShepherdWorkspace, run_ref: str) -> None:
    with ws.mg.read_binding_snapshot((RUN_LEDGER_BINDING,)) as snapshot, pytest.raises(ValueError, match="absent"):
        snapshot.read_raw_entry(RUN_LEDGER_BINDING, "data/" + staging_path(run_ref), maximum=MAX_TEXT_BYTES)


@pytest.mark.parametrize("backend", [None, "copy"])
def test_text_bytes_through_selection_and_checkout(tmp_path: Path, backend: str | None) -> None:
    _init(tmp_path)
    text = "😄" * (MAX_TEXT_BYTES // 4 - 1) + "\r\n\na"
    assert len(text.encode()) == MAX_TEXT_BYTES
    name = "README.md"
    with sp.open(tmp_path, backend=backend) as ws:
        repo = ws.git_repo()
        assert ws.read_text(repo=repo.readonly(), path=name) == "original\n"
        run = ws.propose(repo=repo, path=name, text=text)
        assert run.output().read_text(name) == text
        assert run.output().changed_paths == (name,)
        assert run.record.enforcement == "advisory"
        assert run.record.args_ref is not None
        args = get_run_args(ws.mg, run.record.args_ref)
        assert args
        assert len(json.dumps(args)) < 4096
        payload = args["payload"]
        assert payload["content"]["byte_length"] == MAX_TEXT_BYTES
        assert payload["content"]["content_digest"] == "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        assert payload["content"]["origin"] == "caller"
        _check_released(ws, run.run_ref)
        run.output().select()
        assert (tmp_path / name).read_bytes() == b"original\n"
        with pytest.raises(ValueError, match="current selected"):
            ws.read_text(repo=repo, path=name)

    with sp.open(tmp_path, backend=backend) as ws:
        assert ws.read_text(repo=ws.git_repo(), path=name) == text
        assert ws.mg.push().total_operations == 1
        assert (tmp_path / name).read_bytes() == text.encode()
        assert ws.mg.push().total_operations == 0
        assert len(ws.tasks.list()) == 1


def test_invalid_files_refuse_before_registration(tmp_path: Path) -> None:
    (tmp_path / "binary").write_bytes(b"\xff")
    (tmp_path / "nul").write_bytes(b"before\x00after")
    _init(tmp_path)
    with sp.open(tmp_path, backend="copy") as ws:
        repo = ws.git_repo()
        world = ws.mg.world_oid()
        with pytest.raises(FileNotFoundError):
            ws.read_text(repo=repo, path="missing")
        with pytest.raises(UnicodeDecodeError):
            ws.read_text(repo=repo, path="binary")
        with pytest.raises(ValueError, match="NUL"):
            ws.read_text(repo=repo, path="nul")
        with pytest.raises(WorkspaceControlError, match="authority"):
            ws.propose(repo=repo.readonly(), path="file", text="x")
        foreign = replace(repo, basis=replace(repo.basis, resource_id="another"))
        with pytest.raises(ValueError, match="current selected"):
            ws.propose(repo=foreign, path="file", text="x")
        for path in (".git/config", ".vcscore/HEAD", ".jj/repo", "a/../b", "./file", "file/", "f//b", "binary", "nul"):
            with pytest.raises(ValueError):
                ws.propose(repo=repo, path=path, text="file")
        for bad in ("x" * (MAX_TEXT_BYTES + 1), "😀" * (MAX_TEXT_BYTES // 4) + "x", "\ud800", "a\x00b"):
            with pytest.raises(ValueError):
                ws.propose(repo=repo, path="file", text=bad)
        edit = prepare_text(ws.mg, {"output_path": "file", "output_text": "😀" * (MAX_TEXT_BYTES // 4 - 1) + "aab"})
        assert edit.byte_length == MAX_TEXT_BYTES - 1
        assert ws.mg.world_oid() == world
        assert not ws.tasks.list()
        assert not ws.runs.list()


def test_local_edit_keeps_disjoint_selection_and_detects_drift(tmp_path: Path) -> None:
    _init(tmp_path)
    with sp.open(tmp_path, backend="copy") as ws:
        ws.propose(repo=ws.git_repo(), path="README.md", text="selected").output().select()
    driver = tmp_path / "driver.py"
    driver.write_bytes(b"# v2\r\n")
    readme = tmp_path / "README.md"
    readme.write_bytes(b"conflicting edit")
    with sp.open(tmp_path, backend="copy") as ws:
        repo = ws.git_repo()
        with pytest.raises(ValueError, match="conflicts"):
            ws.propose_local(repo=repo, path="README.md")
        run = ws.propose_local(repo=repo, path="driver.py")
        assert run.output().read_text("driver.py") == "# v2\r\n"
        args = get_run_args(ws.mg, run.record.args_ref)
        assert args["payload"]["content"]["origin"] == "checkout"
        run.output().select()
        assert ws.read_text(repo=ws.git_repo(), path="README.md") == "selected"
        assert readme.read_bytes() == b"conflicting edit"
    readme.write_bytes(b"original\n")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.mg.plan_push()
    driver.write_bytes(b"further changes")
    with sp.open(tmp_path, backend="copy") as ws, pytest.raises(RuntimeError, match=r"driver\.py"):
        ws.mg.push()
    assert readme.read_bytes() == b"original\n"
    driver.write_bytes(b"# v2\r\n")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.mg.push()
        assert driver.read_bytes() == b"# v2\r\n"
        assert readme.read_bytes() == b"selected"


def test_empty_noop_and_explicit_writer_observe_file_bound(tmp_path: Path) -> None:
    _init(tmp_path)
    with sp.open(tmp_path, backend="copy") as ws:
        first = ws.propose(repo=ws.git_repo(), path="note", text="")
        assert first.output().read_file("note") == (b"", 0o100644)
        first.output().select()
        again = ws.propose(repo=ws.git_repo(), path="note", text="")
        assert again.output().changed_paths == ()
        args = get_run_args(ws.mg, again.record.args_ref)
        assert args["payload"]["content"]["changed"] is False
        again.output().discard()
        task = ws.tasks.task(writer_spec().name)
        newlines = "\n" * 32768
        last = task.run(
            repo=ws.git_repo(),
            output_path="note",
            output_text=newlines,
            placement="advisory",
            runtime={"provider": "static"},
        )
        assert last.output().read_text("note") == newlines
        last.output().discard()
        assert len(ws.tasks.list()) == 1


def test_changed_descriptor_refuses_and_releases_only_owned_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init(tmp_path)
    write = TextEdit.write

    def changed(self: TextEdit, root: Path) -> bool:
        self._data = b"different"
        return write(self, root)

    with sp.open(tmp_path, backend="copy") as ws:
        repo = ws.git_repo()
        with monkeypatch.context() as fault:
            fault.setattr(TextEdit, "write", changed)
            with pytest.raises(WorkspaceControlError, match="descriptor changed"):
                ws.propose(repo=repo, path="file", text="original")
        failed = ws.runs.show("@latest")
        assert failed.status == "failed"
        _check_released(ws, failed.run_ref)
        assert ws.git_repo().basis.head == repo.basis.head
        retry = ws.propose(repo=repo, path="file", text="corrected")
        retry.output().discard()
        assert not (tmp_path / "file").exists()


@pytest.mark.parametrize("phase", ["stage", "write", "terminal"])
def test_interrupted_publication_has_atomic_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    """A lost start or terminal reply and an interrupt during writing have distinct outcomes."""
    _init(tmp_path)
    with sp.open(tmp_path, backend="copy") as ws:
        repo = ws.git_repo()
        publish, write, terminal = ws.runs._publish_record, TextEdit.write, ws.runs._publish_terminal_record
        reached = []

        def check_staged() -> None:
            current = ws.runs.show("@latest")
            assert current.status == "running"
            with ws.mg.read_binding_snapshot((RUN_LEDGER_BINDING,)) as snapshot:
                data = snapshot.read_raw_entry(
                    RUN_LEDGER_BINDING, "data/" + staging_path(current.run_ref), maximum=MAX_TEXT_BYTES
                )
                assert data == b"staged\r\n"
                reached.append(current.run_ref)

        def stop_stage(record, **kwargs) -> None:
            publish(record, **kwargs)
            check_staged()
            raise KeyboardInterrupt

        def stop_writer(edit: TextEdit, root: Path) -> None:
            check_staged()
            write(edit, root)
            raise KeyboardInterrupt

        def stop_terminal(record):
            if reached:
                return terminal(record)
            check_staged()
            terminal(record)
            raise KeyboardInterrupt

        with monkeypatch.context() as fault:
            if phase == "stage":
                fault.setattr(ws.runs, "_publish_record", stop_stage)
            elif phase == "write":
                fault.setattr(TextEdit, "write", stop_writer)
            else:
                fault.setattr(ws.runs, "_publish_terminal_record", stop_terminal)
            with pytest.raises(KeyboardInterrupt):
                ws.propose(repo=repo, path="pending", text="staged\r\n")
        (run_ref,) = reached

    with sp.open(tmp_path, backend="copy") as ws:
        row = ws.runs.show(run_ref)
        assert row.status == ("retained" if phase == "terminal" else "cancelled")
        _check_released(ws, run_ref)
        assert not ws.mg.list_orphaned_operations()
        assert not ws.mg.list_orphaned_scope_refs()
        assert ws.git_repo().basis.head == repo.basis.head
        if phase == "terminal":
            out = ws.runs.outputs(run_ref=run_ref)[0]
            assert out.read_text("pending") == "staged\r\n"
            out.discard()
        ws.propose(repo=ws.git_repo(), path="next", text="ok").output().discard()
        assert not (tmp_path / "pending").exists()
        assert not (tmp_path / ".vcscore/prepared-runtime").exists()


@pytest.mark.parametrize("point", ["stage", "seal", "handoff"])
def test_abrupt_stop_before_seal_keeps_bytes_until_explicit_cancel(tmp_path: Path, point: str) -> None:
    """Exercise an actual child process exit between successful execution and seal."""
    import subprocess
    import sys

    from shepherd_dialect.workspace_control.run_ledger import resolve_run_seal

    _init(tmp_path)
    source = """
import os, sys
import shepherd as sp
with sp.open(sys.argv[1], backend="copy") as ws:
    if sys.argv[2] == "stage":
        original = ws.runs._publish_record
        def stop(*args, **kwargs):
            original(*args, **kwargs)
            os._exit(75)
        ws.runs._publish_record = stop
    elif sys.argv[2] == "handoff":
        ws.runs._publish_terminal_record = lambda *args, **kwargs: os._exit(75)
    else:
        ws.mg.seal = lambda *args, **kwargs: os._exit(75)
    ws.propose(repo=ws.git_repo(), path="pending", text="content")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", source, str(tmp_path), point],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert result.returncode == 75, result.stderr
    with sp.open(tmp_path, backend="copy") as ws:
        current = ws.runs.show("@latest")
        assert current.status == "running"
        run_ref = current.run_ref
        with ws.mg.read_binding_snapshot((RUN_LEDGER_BINDING,)) as snapshot:
            assert (
                snapshot.read_raw_entry(RUN_LEDGER_BINDING, "data/" + staging_path(run_ref), maximum=MAX_TEXT_BYTES)
                == b"content"
            )
        if point != "seal":
            other = ws.propose(repo=ws.git_repo(), path="another", text="retry")
            other.output().discard()
            assert ws.runs.show("@latest").run_ref == other.run_ref
        if point == "handoff":
            from vcs_core import InvalidRepositoryStateError

            with pytest.raises(InvalidRepositoryStateError):
                resolve_run_seal(ws.mg, run_ref, cancel=True)
            assert ws.runs.show(run_ref).status == "running"
            with ws.mg.read_binding_snapshot((RUN_LEDGER_BINDING,)) as snapshot:
                assert (
                    snapshot.read_raw_entry(RUN_LEDGER_BINDING, "data/" + staging_path(run_ref), maximum=MAX_TEXT_BYTES)
                    == b"content"
                )
            return
        observed = resolve_run_seal(ws.mg, run_ref, cancel=False)
        assert observed["status"] == "running"
        assert (observed["seal"]["scope_ref"] is None) is (point == "stage")
        assert resolve_run_seal(ws.mg, run_ref, cancel=True)["status"] == "cancelled"
        assert resolve_run_seal(ws.mg, run_ref, cancel=True)["status"] == "cancelled"
        _check_released(ws, run_ref)
        assert not ws.mg.list_orphaned_operations()
        assert not ws.mg.list_orphaned_scope_refs()
    with sp.open(tmp_path, backend="copy") as ws:
        assert ws.runs.show(run_ref).status == "cancelled"
        _check_released(ws, run_ref)
        ws.propose(repo=ws.git_repo(), path="next", text="ok").output().discard()
        assert not (tmp_path / "pending").exists()
        assert not (tmp_path / ".vcscore/prepared-runtime").exists()


@pytest.mark.parametrize("created", [True, False])
def test_reverted_local_proposal_blocks_every_checkout_effect(tmp_path: Path, created: bool) -> None:
    """An old file or absence was admissible before capture, never after local selection."""
    _init(tmp_path)
    name = "new.py" if created else "driver.py"
    local = tmp_path / name
    local.write_bytes(b"reviewed\r\n")
    with sp.open(tmp_path, backend="copy") as ws:
        repo = ws.git_repo()
        captured = ws.propose_local(repo=repo, path=name)
        other = ws.propose(repo=repo, path="A.txt", text="pending")
        if created:
            other.output().select()
            captured.output().refresh().apply()
        else:
            captured.output().select()
            other.output().refresh().apply()
        ws.propose(repo=ws.git_repo(), path="later", text="later").output().select()
        ws.mg.push(dry_run=True)
    if created:
        local.unlink()
    else:
        local.write_bytes(b"# initial\n")
    with sp.open(tmp_path, backend="copy") as ws:
        for preview in (True, False):
            with pytest.raises(RuntimeError, match="local file changed"):
                ws.mg.push(dry_run=preview)
            assert not (tmp_path / "A.txt").exists()
            assert not (tmp_path / "later").exists()
            assert not local.exists() if created else local.read_bytes() == b"# initial\n"
    local.write_bytes(b"reviewed\r\n")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.mg.push()
        assert local.read_bytes() == b"reviewed\r\n"
        assert (tmp_path / "A.txt").read_bytes() == b"pending"
        assert (tmp_path / "later").read_bytes() == b"later"
        assert ws.mg.push().total_operations == 0
        ws.propose(repo=ws.git_repo(), path=name, text="ordinary").output().select()
        ws.mg.push()
        assert local.read_bytes() == b"ordinary"
        assert ws.mg.push().total_operations == 0


def test_unselected_local_proposal_does_not_constrain_checkout(tmp_path: Path) -> None:
    _init(tmp_path)
    local = tmp_path / "driver.py"
    local.write_bytes(b"unselected")
    with sp.open(tmp_path, backend="copy") as ws:
        repo = ws.git_repo()
        observed = ws.propose_local(repo=repo, path="driver.py")
        ws.propose(repo=repo, path="driver.py", text="ordinary").output().select()
        with pytest.raises(WorkspaceControlError, match="overlap"):
            observed.output().refresh().apply()
        observed.output().refresh().discard()
    local.write_bytes(b"# initial\n")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.mg.push()
        assert local.read_bytes() == b"ordinary"
        assert ws.mg.push().total_operations == 0
        ws.propose_local(repo=ws.git_repo(), path="driver.py").output().select()
        assert ws.mg.push().total_operations == 0


def test_frozen_checkout_rechecks_local_observation_during_repair(tmp_path: Path) -> None:
    """An interrupted push cannot authorize overwriting a subsequent physical reversal."""
    from unittest.mock import patch

    from vcs_core.runtime_api import VcsCore

    _init(tmp_path)
    local = tmp_path / "driver.py"
    local.write_bytes(b"observed")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.propose_local(repo=ws.git_repo(), path="driver.py").output().select()
        ws.propose(repo=ws.git_repo(), path="A.txt", text="pending").output().select()
        with (
            patch("vcs_core.materialization.apply_workspace", side_effect=OSError("before checkout")),
            pytest.raises(OSError, match="before checkout"),
        ):
            ws.mg.push()
    local.write_bytes(b"# initial\n")
    owner = VcsCore.from_config(str(tmp_path))
    with pytest.raises(RuntimeError, match="local file changed"):
        owner.recover_materialization(mode="repair")
    assert not (tmp_path / "A.txt").exists()
    assert local.read_bytes() == b"# initial\n"
    local.write_bytes(b"observed")
    owner.recover_materialization(mode="repair")
    with sp.open(tmp_path, backend="copy") as ws:
        assert ws.mg.push().total_operations == 0
        assert local.read_bytes() == b"observed"
        assert (tmp_path / "A.txt").read_bytes() == b"pending"


def test_new_local_then_selected_deletion_checks_the_observed_path(tmp_path: Path) -> None:
    """The file is absent from both checkpoint and final tree, but it is still owned."""
    _init(tmp_path)
    observed = tmp_path / "new.txt"
    observed.write_bytes(b"observed")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.propose_local(repo=ws.git_repo(), path="new.txt").output().select()
        ws.propose(repo=ws.git_repo(), path="A.txt", text="pending").output().select()
        child = ws.mg.fork(ws.mg.ground, "delete-new", hints={"isolated": True})
        (ws.mg.overlay_mount_path_for_scope(child) / "new.txt").unlink()
        ws.mg.seal(child)
        ws.mg.select_retained_output(child.name, parent=ws.mg.ground)
        with pytest.raises(FileNotFoundError):
            ws.read_text(repo=ws.git_repo(), path="new.txt")
        preview = ws.mg.push(dry_run=True)
        changes = {(entry.path, entry.status) for phase in preview.phases for entry in phase.file_changes}
        assert changes == {("A.txt", "added"), ("new.txt", "deleted")}
        assert observed.read_bytes() == b"observed"
        assert not (tmp_path / "A.txt").exists()
    observed.write_bytes(b"later")
    with sp.open(tmp_path, backend="copy") as ws, pytest.raises(RuntimeError, match="local file changed"):
        ws.mg.push()
    assert observed.read_bytes() == b"later"
    assert not (tmp_path / "A.txt").exists()
    observed.write_bytes(b"observed")
    with sp.open(tmp_path, backend="copy") as ws:
        ws.mg.push()
        assert not observed.exists()
        assert (tmp_path / "A.txt").read_bytes() == b"pending"
        assert ws.mg.push().total_operations == 0


def test_selected_change_can_return_to_scalar_bytes_before_checkout(tmp_path: Path) -> None:
    """Isolation must compare against the selected tree even when physical bytes differ."""
    _init(tmp_path)
    with sp.open(tmp_path, backend="copy") as ws:
        ws.propose(repo=ws.git_repo(), path="driver.py", text="pending").output().select()
        revert = ws.propose(repo=ws.git_repo(), path="driver.py", text="# initial\n")
        assert revert.output().changed_paths == ("driver.py",)
        assert revert.output().read_text("driver.py") == "# initial\n"
        revert.output().select()
        assert ws.read_text(repo=ws.git_repo(), path="driver.py") == "# initial\n"
        assert ws.mg.push().total_operations == 0
