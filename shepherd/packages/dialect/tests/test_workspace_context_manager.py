"""Workspace facade lifecycle ergonomics."""

from __future__ import annotations

import logging

import pytest

from shepherd_dialect.workspace_control import ShepherdWorkspace, WorkspaceControlError


class FakeMg:
    def __init__(self, *, close_error: Exception | None = None) -> None:
        self.close_error = close_error
        self.deactivate_calls = 0

    def deactivate(self) -> None:
        self.deactivate_calls += 1
        if self.close_error is not None:
            raise self.close_error


def test_workspace_context_manager_returns_self_and_closes() -> None:
    mg = FakeMg()
    ws = ShepherdWorkspace(mg)

    with ws as entered:
        assert entered is ws
        assert not ws.closed

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_workspace_close_is_idempotent() -> None:
    mg = FakeMg()
    ws = ShepherdWorkspace(mg)

    ws.close()
    ws.close()

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_workspace_context_closes_and_preserves_body_exception() -> None:
    mg = FakeMg()
    ws = ShepherdWorkspace(mg)

    with pytest.raises(ValueError, match="body failed"), ws:
        raise ValueError("body failed")

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_workspace_context_close_failure_does_not_mask_body_exception(caplog: pytest.LogCaptureFixture) -> None:
    mg = FakeMg(close_error=RuntimeError("close failed"))
    ws = ShepherdWorkspace(mg)

    with (
        caplog.at_level(logging.WARNING, logger="shepherd_dialect.workspace_control.workspace"),
        pytest.raises(ValueError, match="body failed") as exc_info,
        ws,
    ):
        raise ValueError("body failed")

    assert ws.closed
    assert mg.deactivate_calls == 1
    assert "close() also failed" in "\n".join(getattr(exc_info.value, "__notes__", ()))
    assert "close() failed during exception cleanup" in caplog.text
    mg.close_error = None
    ws.close()
    ws.close()
    assert mg.deactivate_calls == 2


def test_workspace_context_close_failure_without_body_exception_propagates() -> None:
    mg = FakeMg(close_error=RuntimeError("close failed"))
    ws = ShepherdWorkspace(mg)

    with pytest.raises(RuntimeError, match="close failed"), ws:
        pass

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_closed_workspace_mutation_surfaces_reopen_remedy() -> None:
    ws = ShepherdWorkspace(FakeMg())
    ws.close()

    with pytest.raises(WorkspaceControlError, match=r"facade is closed.*reacquire"):
        ws.release(object())  # type: ignore[arg-type]


@pytest.mark.parametrize("fail_body", [True, False])
def test_substrate_cleanup_retries_only_failed_owner(tmp_path, monkeypatch, fail_body):
    """An actual host must preserve a failed substrate and the primary body error."""
    from shepherd_dialect.host_bootstrap import initialize_workspace

    initialize_workspace(tmp_path)
    ws = ShepherdWorkspace.discover(tmp_path)
    first, second = ws.mg.lifecycle_substrates[:2]
    calls = []
    deactivate_first = first.deactivate
    deactivate_second = second.deactivate

    def fail_once():
        calls.append("first")
        if calls.count("first") == 1:
            raise RuntimeError("fixture cleanup")
        deactivate_first()

    def cleanup():
        calls.append("second")
        deactivate_second()

    monkeypatch.setattr(first, "deactivate", fail_once)
    monkeypatch.setattr(second, "deactivate", cleanup)
    with pytest.raises(ValueError if fail_body else RuntimeError) as failure, ws:
        if fail_body:
            raise ValueError("fixture body")
    if fail_body:
        assert str(failure.value) == "fixture body"
        assert "fixture cleanup" in str(failure.value.__notes__)
    else:
        assert str(failure.value) == "fixture cleanup"
    assert (tmp_path / ".vcscore/session.lock").exists()
    ws.close()
    ws.close()
    assert calls == ["second", "first", "first"]
    with ShepherdWorkspace.discover(tmp_path) as reopened:
        assert not reopened.closed


def test_live_handles_refuse_storage_after_close(tmp_path, monkeypatch):
    import shepherd as sp

    from shepherd_dialect.host_bootstrap import initialize_workspace
    from shepherd_dialect.workspace_control.agent_spec import writer_spec

    setup = initialize_workspace(tmp_path, adopt="worktree", init_git=True, require_git=True)
    with sp.open(tmp_path, backend="copy") as ws:
        identity = ws.ref
        assert identity.id == setup.workspace_id
        flow = ws.flows.open(name="before")
        run = ws.edit("file", "draft")
        task = ws.tasks.task(writer_spec().name)
        output = run.output()
        artifact = output.artifact("file")
        changes = run.changeset()
        assert task.definition is not None
        assert ws.flows.get(flow.flow_id).name == flow.name
        assert artifact.read_text() == "draft"
        core = ws.mg
    assert run.record.status == run.status == "retained"
    assert run.ref.id == run.run_ref
    assert sp.WorkspaceRef.from_payload(identity.to_payload()) == identity
    assert output.changed_paths == changes.changed_paths == ("file",)
    with monkeypatch.context() as patch:
        for method in (
            "read_selected_binding_revision",
            "read_selected_binding_json_entry",
            "retained_workspace_handoff",
        ):
            patch.setattr(core, method, lambda *a, **kw: pytest.fail("a closed session consulted storage"))
        for read in (
            lambda: ws.mg,
            lambda: ws.runs[run.ref],
            lambda: ws.runs.show(run.ref),
            lambda: ws.runs.outputs(run_ref=run.ref),
            ws.runs.list,
            run.refresh,
            run.trace,
            run.select,
            run.to_json,
            lambda: run.output_state,
            lambda: run.read_text("file"),
            output.refresh,
            lambda: output.read_file("file"),
            changes.refresh,
            artifact.read_text,
            artifact.to_input,
            lambda: task.definition,
            task.to_json,
            ws.tasks.list,
            ws.flows.list,
            lambda: ws.flows.get(flow.flow_id),
            lambda: ws.flows.open(name="after"),
            flow.runs,
            flow.trace,
        ):
            with pytest.raises(WorkspaceControlError, match="closed"):
                read()
    with sp.open(tmp_path, activate=False) as inspection:
        assert inspection.ref == identity
        assert [item.name for item in inspection.flows.list()] == ["before"]
        observed = inspection.runs[run.ref]
        assert observed.output_state == "unconsumed"
        with pytest.raises(WorkspaceControlError, match="execution"):
            inspection.edit("file", "should not run")
        with pytest.raises(WorkspaceControlError, match="execution"):
            inspection.flows.open(name="after")
        with pytest.raises(WorkspaceControlError, match="execution"):
            observed.select()
        with pytest.raises(WorkspaceControlError, match="inspection"):
            inspection.runs.repair_seal(run.run_ref, cancel=True)
    with sp.open(tmp_path, backend="copy") as reopened:
        assert reopened.ref == identity
        assert [item.name for item in reopened.flows.list()] == ["before"]
        assert reopened.runs[run.ref].output_state == "unconsumed"
        reopened.runs[run.ref].discard()


def test_prior_advanced_handle_requires_current_citation(tmp_path):
    """A cached descriptor cannot authorize reads or settlement after evidence disappears."""
    import shepherd as sp
    from shepherd2.trace_store import TraceStoreError

    from shepherd_dialect.host_bootstrap import initialize_workspace

    initialize_workspace(tmp_path, adopt="worktree", init_git=True, require_git=True)
    with sp.open(tmp_path, backend="copy") as ws:
        run = ws.edit("path", "draft")
        held = run.output()
        original = ws.trace_store_path
        parked = original.with_name("held")
        original.rename(parked)
        try:
            assert ws.runs[run.ref].record == run.record
            for operation in (
                lambda: run.output_state,
                lambda: run.read_text("path"),
                lambda: held.read_text("path"),
                lambda: held.changeset().read_file("path"),
                held.as_readonly_git_repo,
                held.inspect,
                held.select,
                held.discard,
            ):
                with pytest.raises(TraceStoreError, match="trace database"):
                    operation()
                assert not original.exists()
        finally:
            parked.rename(original)
        assert held.read_text("path") == "draft"
        assert run.output_state == "unconsumed"
        run.release()
        assert held.refresh().state == "released"
        with pytest.raises(WorkspaceControlError, match="unconsumed"):
            held.select()
