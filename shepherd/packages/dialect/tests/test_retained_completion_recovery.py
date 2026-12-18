"""A stopped coordinator leaves exactly one recoverable proposal and its original execution."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import shepherd as sp

from shepherd_dialect.host_bootstrap import initialize_workspace
from shepherd_dialect.workspace_control import WorkspaceControlError
from shepherd_dialect.workspace_control.ledger_contracts import RUN_LEDGER_BINDING
from shepherd_dialect.workspace_control.output_publication import publish_run_output_descriptor
from shepherd_dialect.workspace_control.outputs import run_output_publication_from_retained_row
from shepherd_dialect.workspace_control.text_edits import MAX_TEXT_BYTES, staging_path
from shepherd_dialect.workspace_control.workspace import RunControlClient

BASE = "original\n"
EDIT = "snowman ☃\r\n"
EXIT = 79


def _stop(point: str, run_id: str) -> None:
    """Kill the coordinator between durable writes, bypassing Python cleanup."""
    from shepherd.cli import main
    from shepherd2.trace_store import SQLiteTraceStore

    terminal = RunControlClient._publish_terminal_record

    def at_terminal(client, record, *args, **kwargs):
        assert point in {"trace", "reply"}, f"missed {point} boundary"
        assert record.status == "retained"
        assert record.outputs
        assert record.operation_refs.trace_head
        # Observe what the original process actually saw, outside the project.
        Path("../terminal.json").write_text(json.dumps(record.to_json()))
        if point == "reply":
            terminal(client, record, *args, **kwargs)
        os._exit(EXIT)

    with patch.object(RunControlClient, "_publish_terminal_record", at_terminal):
        if run_id:
            if point == "frontier":
                # The descriptor append committed but the SQLite frontier is still missing.
                SQLiteTraceStore.publish_frontier = lambda *args, **kwargs: os._exit(EXIT)
            main(["run", "repair", "--seal", run_id, "--resume"])
            raise AssertionError("repair missed the terminal publication boundary")
        with sp.open(".", backend="copy") as ws:
            if point in {"handoff", "seal"}:
                target, attr = (ws.mg._seal, "write_prepared_seal_handoff") if point == "handoff" else (ws.mg, "seal")
                original = getattr(target, attr)

                def after(*args, **kwargs):
                    original(*args, **kwargs)
                    os._exit(EXIT)

                setattr(target, attr, after)
            elif point == "preseal":
                ws.mg.seal = lambda *args, **kwargs: os._exit(EXIT)
            elif point == "stage":
                publish = ws.runs._publish_record

                def staged(*args, **kwargs):
                    publish(*args, **kwargs)
                    os._exit(EXIT)

                ws.runs._publish_record = staged
            elif point == "descriptor":
                ws.runs._append_run_trace = lambda *args, **kwargs: os._exit(EXIT)
            if point == "trace":
                ws.edit("note", sp.FROM_CHECKOUT)
            else:
                ws.edit("note", BASE if point == "descriptor" else EDIT)


def _interrupt(project: Path, point: str, run_id: str = "") -> None:
    call = "import runpy, sys; runpy.run_path(sys.argv[1])['_stop'](*sys.argv[2:])"
    result = subprocess.run(
        [sys.executable, "-I", "-c", call, str(Path(__file__).resolve()), point, run_id],
        cwd=project,
        timeout=120,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == EXIT, result.stdout + result.stderr


def _repair(project: Path, run_id: str, *options: str, refuse: bool = False):
    result = subprocess.run(
        [Path(sys.executable).with_name("shepherd"), "run", "repair", "--seal", run_id, *options, "--json"],
        cwd=project,
        timeout=120,
        capture_output=True,
        text=True,
        check=False,
    )
    if refuse:
        assert result.returncode != 0, result.stdout
        assert "Traceback" not in result.stderr, result.stderr
        return result.stderr
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["run_ref"] == run_id
    return receipt


def _staged(ws: sp.ShepherdWorkspace, run_id: str) -> bytes:
    with ws.mg.read_binding_snapshot((RUN_LEDGER_BINDING,)) as snapshot:
        return snapshot.read_raw_entry(RUN_LEDGER_BINDING, "data/" + staging_path(run_id), maximum=MAX_TEXT_BYTES)


@pytest.mark.parametrize("point", ["handoff", "seal", "descriptor", "trace", "reply"])
def test_resume_retained_proposal_after_hard_exit(tmp_path: Path, point: str) -> None:
    """Resume across the seal, output descriptor, trace and terminal ledger writes."""
    project = tmp_path / "project"
    project.mkdir()
    note = project / "note"
    note.write_bytes(BASE.encode())
    initialize_workspace(project, adopt="worktree")
    local = point == "trace"
    if local:
        note.write_bytes(EDIT.encode())
    physical = note.read_bytes()
    text = BASE if point == "descriptor" else EDIT  # Include a retained no-op.
    _interrupt(project, point)
    if point == "handoff":
        subprocess.run(
            [Path(sys.executable).with_name("vcs-core"), "activate", "--recover-lifecycle", "resume"],
            cwd=project,
            timeout=120,
            check=True,
        )

    with sp.open(project, backend="copy") as ws:
        before = ws.runs.show("@latest")
        run_id = before.run_ref
        assert before.status == ("retained" if point == "reply" else "running")
        (retained,) = ws.mg.list_retained_outputs()
        assert retained.state == "unconsumed"
        if point != "reply":
            assert _staged(ws, run_id) == text.encode()
            assert not ws.runs.outputs(run_ref=run_id)
        selected = ws.git_repo().basis.head
        # Identical path, bytes and basis cannot identify which child needs repair.
        successor = ws.edit("note", text)
        latest = successor.run_ref
        sibling = successor.output().output_id
        before_repair = ws.mg.world_oid()

    if point == "seal":
        _repair(project, run_id, "--cancel", refuse=True)
        _repair(project, run_id[:-1], "--resume", refuse=True)
        _repair(project, "@latest", "--resume", refuse=True)
        _repair(project, run_id, "--resume", "--cancel", refuse=True)
    if point != "reply":
        inspected = _repair(project, run_id)
        assert inspected["status"] == "running"
        assert inspected["seal"]["phase"] == "retained"
        with sp.open(project, backend="copy") as ws:
            assert ws.mg.world_oid() == before_repair
            assert ws.runs.show(run_id) == before
            assert _staged(ws, run_id) == text.encode()
    if point == "seal":
        _interrupt(project, "frontier", run_id)
        _interrupt(project, "trace", run_id)
        assert _repair(project, run_id)["status"] == "running"

    receipt = _repair(project, run_id, "--resume")
    assert receipt["status"] == "retained"
    with sp.open(project, backend="copy") as ws:
        completed = ws.mg.world_oid()
        if point == "reply":
            assert completed == before_repair
    assert _repair(project, run_id, "--resume") == receipt

    with sp.open(project, backend="copy") as ws:
        assert ws.mg.world_oid() == completed
        assert ws.git_repo().basis.head == selected
        assert ws.runs.show("@latest").run_ref == latest
        assert len(ws.runs.list()) == len(ws.mg.list_retained_outputs()) == 2
        assert not ws.mg.list_orphaned_operations()
        assert not ws.mg.list_orphaned_scope_refs()
        with pytest.raises(ValueError, match="absent"):
            _staged(ws, run_id)
        row = ws.runs.show(run_id)
        assert row.status == "retained"
        assert row.enforcement == "advisory"
        assert row.execution_evidence.enforcement_basis == "explicit_advisory"
        assert row.operation_refs.runtime_operation
        assert row.operation_refs.trace_head
        assert row.terminalization.retained_custody.matches_retained_output(retained)
        (execution,) = row.task_executions
        assert execution.status == "completed"
        assert execution.metadata["execution_scope"]["scope_instance_id"] == retained.scope_instance_id
        assert execution.metadata["launch_confined_attempted"] is False
        assert [event["kind"] for event in execution.metadata["provider_events"]] == [
            "provider.invocation.started",
            "provider.invocation.completed",
        ]
        trace = ws.runs.trace(run_id)
        assert trace.run_ref == run_id
        (event,) = trace.events
        assert event["terminal_status"] == "retained"
        assert event["proposal"] == execution.metadata["proposal"]
        assert event["proposal"]["content"]["origin"] == ("checkout" if local else "caller")
        if point in {"trace", "reply", "seal"}:
            original = json.loads((tmp_path / "terminal.json").read_text())
            for field in ("task_executions", "execution_evidence", "outputs", "operation_refs"):
                assert row.to_json()[field] == original[field]
        (output,) = ws.runs.outputs(run_ref=run_id)
        assert output.output_id != sibling
        assert output.state == "unconsumed"
        assert output.changed_paths == (() if text == BASE else ("note",))
        assert output.read_text("note") == text
        assert output.select().settlement.action == "selected"
        with pytest.raises(WorkspaceControlError, match=r"unconsumed|already settled"):
            output.refresh().select()
        (other,) = ws.runs.outputs(run_ref=latest)
        assert other.output_id == sibling
        assert other.state == "unconsumed"
        other.discard()
        assert ws.read_text(repo=ws.git_repo(), path="note") == text
    assert note.read_bytes() == physical


@pytest.mark.parametrize("other_intent", [False, True])
def test_conflicting_output_descriptor_preserves_original_custody(tmp_path: Path, other_intent: bool) -> None:
    """A different descriptor occupying this run's publication intent must stop replay."""
    (tmp_path / "note").write_bytes(BASE.encode())
    initialize_workspace(tmp_path, adopt="worktree")
    _interrupt(tmp_path, "seal")
    with sp.open(tmp_path, backend="copy") as ws:
        before = ws.runs.show("@latest")
        (retained,) = ws.mg.list_retained_outputs(state="unconsumed")
        draft = run_output_publication_from_retained_row(
            replace(retained, changed_paths=("different",)), trace_ref=before.trace_ref
        )
        if other_intent:
            from shepherd2 import TRUSTED_APPEND_CONTEXT, AppendBatch, AppendGroup
            from shepherd2.trace_store import SQLiteTraceStore

            with SQLiteTraceStore(ws.trace_store_path) as store:
                store.append(
                    TRUSTED_APPEND_CONTEXT,
                    AppendBatch(
                        append_intent_id="different-intent",
                        groups=(
                            AppendGroup(
                                trace_owner_id=before.trace_ref.execution_id, fact_drafts=(draft.descriptor_fact(),)
                            ),
                        ),
                    ),
                )
                count = store.fact_count()
        else:
            conflict = publish_run_output_descriptor(ws.trace_store_path, draft)
        world = ws.mg.world_oid()
    diagnostic = _repair(tmp_path, before.run_ref, "--resume", refuse=True)
    assert "descriptor" in diagnostic or "different content" in diagnostic
    with sp.open(tmp_path, backend="copy") as ws:
        assert ws.mg.world_oid() == world
        assert ws.runs.show(before.run_ref) == before
        assert not ws.runs.outputs(run_ref=before.run_ref)
        assert ws.mg.list_retained_outputs() == (retained,)
        assert _staged(ws, before.run_ref) == EDIT.encode()
        if other_intent:
            with SQLiteTraceStore(ws.trace_store_path) as store:
                assert store.fact_count() == count
        else:
            assert publish_run_output_descriptor(ws.trace_store_path, draft) == conflict
    assert (tmp_path / "note").read_bytes() == BASE.encode()


def test_resume_checks_admitted_and_completed_launch_even_on_replay(tmp_path: Path, monkeypatch) -> None:
    """Never infer missing evidence or accept a changed launch on a lost reply."""
    from vcs_core import runtime_api

    from shepherd_dialect.workspace_control.run_ledger import RunLedgerStore

    (tmp_path / "note").write_bytes(BASE.encode())
    initialize_workspace(tmp_path, adopt="worktree")
    _interrupt(tmp_path, "seal")
    with sp.open(tmp_path, backend="copy") as ws:
        before = ws.runs.show("@latest")
        run_id = before.run_ref
        ledger = RunLedgerStore(ws.mg)
        resolve = runtime_api.resolve_retained_seal

        def incomplete(*args, **kwargs):
            return replace(resolve(*args, **kwargs), evidence={})

        with monkeypatch.context() as fault:
            fault.setattr(runtime_api, "resolve_retained_seal", incomplete)
            with pytest.raises(ValueError, match="missing retained execution"):
                ws.runs.repair_seal(run_id, resume=True)
        ledger.put_current(replace(before, launch_context=replace(before.launch_context, settlement_policy=None)))
        with pytest.raises(ValueError, match="running revision"):
            ws.runs.repair_seal(run_id, resume=True)
        assert _staged(ws, run_id) == EDIT.encode()
        ledger.put_current(before)
        receipt = ws.runs.repair_seal(run_id, resume=True)
        done = ws.runs.show(run_id)
        (execution,) = done.task_executions
        changed = replace(execution, metadata={**execution.metadata, "launch_confined_attempted": 0})
        for altered in (
            replace(done, launch_context=replace(done.launch_context, settlement_policy=None)),
            replace(done, execution_evidence=replace(done.execution_evidence, execution_descriptor=None)),
            replace(done, task_executions=(changed,)),
            replace(done, operation_refs=replace(done.operation_refs, authority_settlement_operation="unrelated")),
        ):
            ledger.put_current(altered)
            world = ws.mg.world_oid()
            with pytest.raises(ValueError, match="completed publication"):
                ws.runs.repair_seal(run_id, resume=True)
            assert ws.mg.world_oid() == world
        ledger.put_current(done)
        assert ws.runs.repair_seal(run_id, resume=True) == receipt
        assert ws.runs.outputs(run_ref=run_id)[0].read_text("note") == EDIT


def test_matching_descriptor_under_another_intent_is_reused(tmp_path: Path) -> None:
    """A descriptor identifies content, even if the first append used a different intent."""
    from shepherd2 import TRUSTED_APPEND_CONTEXT, AppendBatch, AppendGroup
    from shepherd2.kernel.facts import TRUSTED_READ_CONTEXT
    from shepherd2.trace_store import SQLiteTraceStore

    (tmp_path / "note").write_bytes(BASE.encode())
    initialize_workspace(tmp_path, adopt="worktree")
    _interrupt(tmp_path, "seal")
    with sp.open(tmp_path, backend="copy") as ws:
        before = ws.runs.show("@latest")
        (retained,) = ws.mg.list_retained_outputs(state="unconsumed")
        draft = run_output_publication_from_retained_row(retained, trace_ref=before.trace_ref)
        owner = before.trace_ref.execution_id
        with SQLiteTraceStore(ws.trace_store_path) as store:
            receipt = store.append(
                TRUSTED_APPEND_CONTEXT,
                AppendBatch(
                    append_intent_id="other",
                    groups=(AppendGroup(trace_owner_id=owner, fact_drafts=(draft.descriptor_fact(),)),),
                ),
            )
        for _ in range(2):
            assert ws.runs.repair_seal(before.run_ref, resume=True)["status"] == "retained"
        assert ws.runs.outputs(run_ref=before.run_ref)[0].read_text("note") == EDIT
        with SQLiteTraceStore(ws.trace_store_path) as store:
            path = store.read_owner_prefix(TRUSTED_READ_CONTEXT, owner, through=100).owner_paths[owner]
            assert path.count(receipt.fact_ids[0]) == 1


@pytest.mark.parametrize("point", ["seal", "handoff"])
def test_detached_repair_by_exact_workspace_and_run(tmp_path: Path, point: str) -> None:
    """Finish publication in the original store after losing every checkout file."""
    _repair_and_continue(tmp_path, point)


def _repair_and_continue(tmp_path: Path, point: str) -> None:
    import shutil

    project = tmp_path / "project"
    project.mkdir()
    (project / "note").write_bytes(BASE.encode())
    initialize_workspace(project, adopt="worktree", init_git=True, require_git=True)
    with sp.open(project, backend="copy") as ws:
        identity = ws.ref
        twin = ws.edit("note", EDIT)
        sibling = twin.output().output_id
    _interrupt(project, point)
    with sp.open(project, activate=False) as ws:
        pending = ws.runs.show("@latest")
        assert pending.status == "running"
        assert pending.run_ref != twin.run_ref
        run_id = pending.run_ref
    shutil.rmtree(project)

    args = ("--workspace", identity.id)
    _repair(tmp_path, run_id, "--workspace", identity.id[:-1], refuse=True)
    _repair(tmp_path, run_id[:-1], *args, "--resume", refuse=True)
    _repair(tmp_path, "@latest", *args, "--resume", refuse=True)
    _repair(tmp_path, run_id, *args, "--cancel", refuse=True)
    inspected = _repair(tmp_path, run_id, *args)
    assert inspected["status"] == "running"
    assert inspected["seal"]["phase"] == ("handoff" if point == "handoff" else "retained")
    receipt = _repair(tmp_path, run_id, *args, "--resume")
    assert receipt["status"] == "retained"
    for key in ("scope_ref", "scope_instance_id", "runtime_operation"):
        assert receipt["seal"][key] == inspected["seal"][key]
    assert _repair(tmp_path, run_id, *args, "--resume") == receipt
    assert _repair(tmp_path, run_id, *args) == receipt
    assert not project.exists()

    restored = tmp_path / "restored"
    result = subprocess.run(
        [Path(sys.executable).with_name("shepherd"), "workspace", "restore", identity.id, restored],
        cwd=tmp_path,
        timeout=120,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    with sp.open(restored, backend="copy") as ws:
        assert identity == ws.ref
        repaired = ws.runs[run_id]
        assert repaired.trace().run_ref == run_id
        assert repaired.read_text("note") == EDIT
        assert repaired.output().output_id != sibling
        repaired.select()
        with pytest.raises(WorkspaceControlError, match=r"unconsumed|already settled"):
            repaired.select()
        other = ws.runs[twin.run_ref]
        assert other.output().output_id == sibling
        assert other.output_state == "unconsumed"
        other.discard()
        ws.mg.push()
        assert (restored / "note").read_bytes() == EDIT.encode()
        ws.edit("later", "ok").select()
        assert ws.read_text("later") == "ok"


@pytest.mark.parametrize("point", ["stage", "preseal"])
def test_detached_cancellation_requires_exact_idle_owner(tmp_path: Path, point: str) -> None:
    """Refuse a live claim, then explicitly cancel the verified pre-publication attempt twice."""
    import shutil

    project = tmp_path / "project"
    project.mkdir()
    (project / "note").write_bytes(BASE.encode())
    initialize_workspace(project, adopt="worktree", init_git=True, require_git=True)
    _interrupt(project, point)
    with sp.open(project, activate=False) as ws:
        run_id = ws.runs.show("@latest").run_ref
        args = ("--workspace", ws.ref.id)
    with sp.open(project, backend="copy") as ws:
        _repair(tmp_path, run_id, *args, "--cancel", refuse=True)
        assert ws.runs[run_id].status == "running"
    shutil.rmtree(project)
    observed = _repair(tmp_path, run_id, *args)
    assert observed["status"] == "running"
    assert (observed["seal"]["scope_ref"] is None) is (point == "stage")
    _repair(tmp_path, run_id, *args, "--resume", refuse=True)
    cancelled = _repair(tmp_path, run_id, *args, "--cancel")
    assert cancelled["status"] == "cancelled"
    assert _repair(tmp_path, run_id, *args, "--cancel") == cancelled
    assert not project.exists()


@pytest.mark.prepared_native
def test_prepared_worker_after_detached_publication_repair(tmp_path: Path) -> None:
    """Reconcile a lost checkout, then add the first native task to the recovered installation."""
    from vcs_core.testing import local_preparation_available

    if not local_preparation_available():
        if os.environ.get("PREPARATION_REQUIRE_NATIVE") == "1":
            pytest.fail("requires the native runtime")
        pytest.skip("requires the native runtime")
    _repair_and_continue(tmp_path, "seal")
    restored = tmp_path / "restored"
    with sp.open(restored, backend="copy") as ws:
        identity = ws.ref
        task = ws.tasks.register_source(
            task_id="continue_review",
            module="review_task",
            entrypoint="review",
            source_text=(
                "from shepherd import May, ReadWrite, TaskRepo\n"
                "def review(repo: May[TaskRepo, ReadWrite]) -> None:\n"
                "    repo.write('reviewed', repo.read('note'))\n"
            ),
        )
        saved = task.task_ref
    with sp.open(restored, backend="copy") as ws:
        assert ws.ref == identity
        run = ws.run(saved, repo=ws.git_repo(), placement="jail")
        assert run.record.enforcement == "jail"
        assert run.read_text("reviewed") == EDIT
        run.select()
        ws.mg.push()
        assert (restored / "reviewed").read_bytes() == EDIT.encode()
