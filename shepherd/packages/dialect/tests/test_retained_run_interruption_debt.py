"""Caught prepared-host interruption and its bounded recovery obligations."""

import json
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import pytest
from test_prepared_public_lifecycle import (
    SOURCE,
    SYNTHETIC_PLATFORM,
    VALUE_CONTRACT,
    _interrupt_prepared_run_at_launch,
    _workspace,
)
from vcs_core.runtime_api import BindingSnapshot, BindingSnapshotCleanupError, VcsCore
from vcs_core.spi import ExecutionCapability
from vcs_core.testing import shared_runtime_cache_module

from shepherd_dialect.workspace_control import prepared_execution
from shepherd_dialect.workspace_control import workspace as workspace_module
from shepherd_dialect.workspace_control.ledger_contracts import TASK_ARTIFACT_BINDING, TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.run_ledger import publish_terminal_run_record
from shepherd_dialect.workspace_control.task_values import TaskValue
from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace


class StaleInterruptedRunRecord(AssertionError):
    """The prepared host interruption left a durable running record."""


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("close_fails", [False, True])
def test_runtime_lease_cleanup_keeps_primary_and_truthful_disposition(tmp_path, monkeypatch, kind, close_fails):
    primary = kind("launch interrupted")
    cache = shared_runtime_cache_module
    flock, close = cache.fcntl.flock, cache.os.close
    descriptor = None
    pending = False

    def unlock(fd, mode):
        nonlocal descriptor
        if pending and mode == cache.fcntl.LOCK_UN:
            descriptor = fd
            raise OSError("shared runtime unlock failed")
        return flock(fd, mode)

    def release(fd):
        if close_fails and fd == descriptor:
            raise OSError("shared runtime descriptor close failed")
        close(fd)

    def launch(*args, **kwargs):
        nonlocal pending
        pending = True
        raise primary

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        try:
            with monkeypatch.context() as fault:
                fault.setattr(cache.fcntl, "flock", unlock)
                fault.setattr(cache.os, "close", release)
                fault.setattr(ExecutionCapability, "launch_confined", launch)
                with pytest.raises(kind) as raised:
                    workspace.run("work", placement="jail")
            assert raised.value is primary
            diagnostic = primary._shepherd_interruption_diagnostic
            assert diagnostic["runtime_lease_cleanup"] == ("cleanup_pending" if close_fails else "released")
            if close_fails:
                owner = primary._vcscore_interrupted_runtime_lease
                assert owner.fd == descriptor
                with pytest.raises(RuntimeError, match="ambiguous"):
                    owner.close()
                close(descriptor)
            with pytest.raises(OSError):
                os.fstat(descriptor)
            record = workspace.runs.show("@latest")
            assert record.status == "cancelled"
            assert record.terminalization.body_status == "stopped"
            assert record.error["interruption"]["runtime_lease_cleanup"] == diagnostic["runtime_lease_cleanup"]
            assert record.error["interruption"]["secondary_errors"] == diagnostic["secondary_errors"]
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    close(descriptor)


def test_prepared_host_interrupt_record_is_reconciled_after_reopen(tmp_path, monkeypatch):
    workspace, interrupted, admission_closed = _interrupt_prepared_run_at_launch(tmp_path, monkeypatch)
    try:
        if interrupted is None or not admission_closed or workspace.mg.list_orphaned_operations() != ():
            raise RuntimeError("host interruption preconditions failed")
        run_ref = interrupted.run_ref
    finally:
        workspace.close()
    with ShepherdWorkspace.discover(tmp_path / "workspace", backend="copy") as reopened:
        recorded = reopened.runs.show(run_ref)
        if recorded is None:
            raise RuntimeError("interrupted run record is missing")
        if recorded.status == "running" or recorded.terminalization.body_status == "running":
            raise StaleInterruptedRunRecord("interrupted run remains durably running")
        assert recorded.status == "cancelled"
        assert recorded.terminalization.body_status == "stopped"
        assert recorded.terminalization.world_disposition == "discarded"
        assert recorded.task_executions[0].metadata["launch_confined_attempted"] is True
        assert recorded.error["type"] == "KeyboardInterrupt"
        assert recorded.error["interruption"]["admission"] == "released"
    _read_in_another_process(tmp_path / "workspace", run_ref, "cancelled", "stopped", "discarded")


def _read_in_another_process(root, run_ref, status, body, world):
    script = """
import json, sys
from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace
with ShepherdWorkspace.discover(sys.argv[1], backend='copy') as workspace:
    record = workspace.runs.show(sys.argv[2])
    assert record.status == sys.argv[3]
    assert record.terminalization.body_status == sys.argv[4]
    assert record.terminalization.world_disposition == sys.argv[5]
    diagnostic = record.error['interruption'] if record.error else record.task_executions[0].metadata['interruption']
    assert diagnostic['run_ref'] == record.run_ref
    assert not workspace.mg.list_orphaned_operations()
    print(json.dumps({'run_ref': record.run_ref, 'status': record.status,
        'custody': record.terminalization.retained_custody_ref, 'outputs': list(record.outputs)}))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(root), run_ref, status, body, world],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)


def _value_workspace(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, VALUE_CONTRACT)
    monkeypatch.setattr(workspace_module, "native_jail_available", lambda: True)
    monkeypatch.setattr(prepared_execution, "runtime_platform", lambda: SYNTHETIC_PLATFORM)
    workspace.tasks.register_source(task_id="work", module="work", entrypoint="work", source_text=SOURCE)
    return workspace


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("phase", ["before_running", "admission", "launch"])
def test_original_interrupt_and_actual_preseal_disposition(tmp_path, monkeypatch, kind, phase):
    primary = kind("original host stop")

    def interrupt(*_args, **_kwargs):
        raise primary

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        if phase == "before_running":
            monkeypatch.setattr(workspace.runs, "_publish_record", interrupt)
        elif phase == "admission":
            monkeypatch.setattr(prepared_execution, "admit_selected_task", interrupt)
        else:
            monkeypatch.setattr(ExecutionCapability, "launch_confined", interrupt)
        with pytest.raises(kind) as raised:
            workspace.run("work", placement="jail")
        assert raised.value is primary
        assert not workspace.mg.list_orphaned_operations()
        if phase == "before_running":
            assert workspace.runs.list() == ()
            assert not getattr(primary, "__notes__", ())
            return
        record = workspace.runs.show("@latest")
        assert record.status == "cancelled"
        assert record.terminalization.body_status == "stopped"
        assert record.terminalization.world_disposition == ("none" if phase == "admission" else "discarded")
        assert record.outputs == {}
        assert workspace.mg.list_retained_outputs() == ()
        assert primary._shepherd_interruption_diagnostic["admission"] == "released"


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize(
    "phase", ["seal_return", "retained_return", "output_publication", "trace_publication", "terminal_publication"]
)
def test_postseal_interrupt_preserves_completed_body_and_publication(tmp_path, monkeypatch, kind, phase):
    primary = kind("postseal host stop")

    def completed(_execution, *_args, **_kwargs):
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "schema": "shepherd.prepared_task_result.v1",
                    "status": "ok",
                    "value": TaskValue.from_value(1).to_json(),
                }
            ),
            "",
        )

    def interrupt(*_args, **_kwargs):
        raise primary

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        monkeypatch.setattr(ExecutionCapability, "launch_confined", completed)
        with monkeypatch.context() as fault:
            if phase == "retained_return":
                execute = workspace.runs._execute_nucleus_retained_run

                def interrupt_after_execution(**kwargs):
                    execute(**kwargs)
                    raise primary

                fault.setattr(workspace.runs, "_execute_nucleus_retained_run", interrupt_after_execution)
            elif phase == "seal_return":
                seal = workspace.mg.seal

                def interrupt_after_seal(*args, **kwargs):
                    seal(*args, **kwargs)
                    raise primary

                fault.setattr(workspace.mg, "seal", interrupt_after_seal)
            elif phase == "output_publication":
                fault.setattr(workspace_module, "_nucleus_output_citations_for_sealed_execution", interrupt)
            elif phase == "trace_publication":
                fault.setattr(workspace.runs, "_append_run_trace", interrupt)
            else:
                publish = workspace.runs._publish_terminal_record

                def first_publication(record):
                    if "interruption" not in record.task_executions[0].metadata:
                        raise primary
                    return publish(record)

                fault.setattr(workspace.runs, "_publish_terminal_record", first_publication)
            with pytest.raises(kind) as raised:
                workspace.run("work", placement="jail")
        assert raised.value is primary
        record = workspace.runs.show("@latest")
        assert record.status == "retained"
        assert record.terminalization.body_status == "completed"
        assert record.terminalization.world_disposition == "retained"
        assert record.task_executions[0].status == "completed"
        assert record.terminalization.output_publication_status == (
            "pending" if phase in {"seal_return", "retained_return", "output_publication"} else "published"
        )
        assert workspace.mg.list_retained_outputs()[0].state == "unconsumed"
        assert primary._shepherd_interruption_diagnostic["phase"] == (
            "execution" if phase in {"seal_return", "retained_return"} else phase
        )
        assert primary._shepherd_interruption_diagnostic["terminal_persistence"] == "persisted"
        workspace.runs.publish_retained_workspace_output(record.run_ref)
        workspace.runs.publish_retained_workspace_output(record.run_ref)
        output = workspace.runs.outputs(run_ref=record.run_ref)[0]
        output.discard()
    readback = _read_in_another_process(tmp_path / "workspace", record.run_ref, "retained", "completed", "retained")
    assert readback["custody"] == record.terminalization.retained_custody_ref


@pytest.mark.parametrize(("publication_fault", "cleanup_fault"), [(True, False), (False, True), (True, True)])
@pytest.mark.parametrize("sealed", [False, True])
def test_interrupt_secondary_failures_keep_exact_retry_owners(
    tmp_path, monkeypatch, publication_fault, cleanup_fault, sealed
):
    primary = KeyboardInterrupt("original interruption")

    def interrupt(*_args, **_kwargs):
        raise primary

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        original_citations = workspace_module._nucleus_output_citations_for_sealed_execution
        if sealed:
            monkeypatch.setattr(
                ExecutionCapability,
                "launch_confined",
                lambda *_args, **_kwargs: subprocess.CompletedProcess(
                    [],
                    0,
                    json.dumps(
                        {
                            "schema": "shepherd.prepared_task_result.v1",
                            "status": "ok",
                            "value": TaskValue.from_value(1).to_json(),
                        }
                    ),
                    "",
                ),
            )
            monkeypatch.setattr(workspace_module, "_nucleus_output_citations_for_sealed_execution", interrupt)
        else:
            monkeypatch.setattr(ExecutionCapability, "launch_confined", interrupt)
        admit = prepared_execution.admit_selected_task
        release_fault = cleanup_fault

        def admission(*args, **kwargs):
            admitted = admit(*args, **kwargs)
            snapshot = admitted._snapshot
            close = snapshot.close

            def release():
                if release_fault:

                    def unavailable_store(*_args, **_kwargs):
                        raise OSError("injected reader release failure")

                    with monkeypatch.context() as fault:
                        fault.setattr(snapshot._manager, "store", unavailable_store)
                        close()
                else:
                    close()

            monkeypatch.setattr(snapshot, "close", release)
            return admitted

        def unavailable_publication(*_args, **_kwargs):
            raise OSError("injected terminal write failure")

        monkeypatch.setattr(prepared_execution, "admit_selected_task", admission)
        with monkeypatch.context() as fault:
            if publication_fault:
                fault.setattr(workspace.runs, "_publish_terminal_record", unavailable_publication)
            with pytest.raises(KeyboardInterrupt) as raised:
                workspace.run("work", placement="jail")
        assert raised.value is primary
        diagnostic = primary._shepherd_interruption_diagnostic
        recorded = workspace.runs.show(diagnostic["run_ref"])
        assert diagnostic["terminal_persistence"] == ("pending" if publication_fault else "persisted")
        assert diagnostic["admission"] == ("cleanup_pending" if cleanup_fault else "released")
        phases = {error["phase"] for error in diagnostic["secondary_errors"]}
        assert ("terminal_publication" in phases) is publication_fault
        assert ("admission_cleanup" in phases) is cleanup_fault
        assert recorded.status == ("running" if publication_fault else "retained" if sealed else "cancelled")
        assert diagnostic["terminal_retry_owner"].endswith("publish_terminal_run_record")
        assert diagnostic["run_ref"] in primary.__notes__[-1]
        if cleanup_fault:
            assert isinstance(primary.__cause__, BindingSnapshotCleanupError)
            assert diagnostic["admission_retry"] == "error.__cause__.snapshot.close()"
            release_fault = False
            primary.__cause__.snapshot.close()
            primary.__cause__.snapshot.close()
        retry_record = primary._shepherd_interrupted_terminal_record
        publish_terminal_run_record(workspace.mg, retry_record)
        publish_terminal_run_record(workspace.mg, retry_record)
        assert workspace.runs.show(recorded.run_ref).status == ("retained" if sealed else "cancelled")
        assert not workspace.mg.list_orphaned_operations()
        if sealed:
            monkeypatch.setattr(workspace_module, "_nucleus_output_citations_for_sealed_execution", original_citations)
            workspace.runs.publish_retained_workspace_output(recorded.run_ref)
        next_run = workspace.propose(repo=workspace.git_repo(), path="recovered.txt", text="ok")
        assert next_run.status == "retained"
    _read_in_another_process(
        tmp_path / "workspace",
        recorded.run_ref,
        "retained" if sealed else "cancelled",
        "completed" if sealed else "stopped",
        "retained" if sealed else "discarded",
    )


def test_stale_record_mutation_control(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_module._RetainedRunInterruption, "_publish_interruption_record", lambda *_args: None)
    with pytest.raises(StaleInterruptedRunRecord):
        test_prepared_host_interrupt_record_is_reconciled_after_reopen(tmp_path, monkeypatch)


def test_lost_running_receipt_uses_exact_durable_readback(tmp_path, monkeypatch):
    primary = SystemExit("start receipt interrupted")
    with _value_workspace(tmp_path, monkeypatch) as workspace:
        publish = workspace.runs._publish_record

        def lost_receipt(record, **kwargs):
            publish(record, **kwargs)
            raise primary

        monkeypatch.setattr(workspace.runs, "_publish_record", lost_receipt)
        with pytest.raises(SystemExit) as raised:
            workspace.run("work", placement="jail")
        assert raised.value is primary
        recorded = workspace.runs.show("@latest")
        assert recorded.status == "cancelled"
        assert recorded.terminalization.body_status == "stopped"
        assert recorded.terminalization.world_disposition == "none"
        assert recorded.task_executions == ()
        assert recorded.error["interruption"]["phase"] == "running_publication"


def test_terminal_receipt_failure_does_not_deny_a_committed_terminal_row(tmp_path, monkeypatch):
    primary = KeyboardInterrupt("host stopped")
    with _value_workspace(tmp_path, monkeypatch) as workspace:
        monkeypatch.setattr(
            ExecutionCapability, "launch_confined", lambda *_args, **_kwargs: (_ for _ in ()).throw(primary)
        )
        publish = workspace.runs._publish_terminal_record

        def lost_receipt(record):
            publish(record)
            raise OSError("terminal receipt unavailable after commit")

        monkeypatch.setattr(workspace.runs, "_publish_terminal_record", lost_receipt)
        with pytest.raises(KeyboardInterrupt) as raised:
            workspace.run("work", placement="jail")
        assert raised.value is primary
        diagnostic = primary._shepherd_interruption_diagnostic
        assert diagnostic["terminal_persistence"] == "persisted"
        assert len(diagnostic["secondary_errors"]) == 2
        record = workspace.runs.show(diagnostic["run_ref"])
        assert record.status == "cancelled"
        assert record.error["interruption"]["secondary_errors"]


def test_unproved_discard_remains_explicitly_unresolved(tmp_path, monkeypatch):
    primary = KeyboardInterrupt("host stop before failed discard")

    def interrupt(*_args, **_kwargs):
        raise primary

    def unavailable_discard(*_args, **_kwargs):
        raise OSError("injected core discard failure")

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        monkeypatch.setattr(ExecutionCapability, "launch_confined", interrupt)
        discard = workspace.mg.discard
        with monkeypatch.context() as fault:
            fault.setattr(workspace.mg, "discard", unavailable_discard)
            with pytest.raises(KeyboardInterrupt) as raised:
                workspace.run("work", placement="jail")
        assert raised.value is primary
        record = workspace.runs.show("@latest")
        diagnostic = primary._shepherd_interruption_diagnostic
        assert record.status == "running"
        assert diagnostic["terminal_persistence"] == "pending"
        assert diagnostic["diagnostic_persistence"] == "persisted"
        assert diagnostic["secondary_errors"][0]["phase"] == "world_disposition"
        assert record.task_executions[0].metadata["interruption"]["execution_scope"] == diagnostic["execution_scope"]
        assert primary._shepherd_interrupted_terminal_record is None
        scope = workspace.mg.lookup_scope(diagnostic["execution_scope"]["scope_name"])
        assert scope is not None
        discard(scope)


@pytest.mark.parametrize("body_kind", [None, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("cleanup_kind", [KeyboardInterrupt, SystemExit])
def test_raw_admission_release_interrupt_keeps_first_interrupt_and_exact_owner(
    tmp_path, monkeypatch, body_kind, cleanup_kind
):
    body = None if body_kind is None else body_kind("original body interruption")
    cleanup = cleanup_kind("reader release interrupted")
    pending = True
    owners = []

    def launch(*_args, **_kwargs):
        if body is not None:
            raise body
        return subprocess.CompletedProcess(
            [],
            0,
            json.dumps(
                {
                    "schema": "shepherd.prepared_task_result.v1",
                    "status": "ok",
                    "value": TaskValue.from_value(1).to_json(),
                }
            ),
            "",
        )

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        admit = prepared_execution.admit_selected_task

        def admission(*args, **kwargs):
            admitted = admit(*args, **kwargs)
            owners.append(admitted)
            close = admitted.close

            def release():
                if pending:
                    raise cleanup
                close()

            monkeypatch.setattr(admitted, "close", release)
            return admitted

        monkeypatch.setattr(prepared_execution, "admit_selected_task", admission)
        monkeypatch.setattr(ExecutionCapability, "launch_confined", launch)
        expected = body if body is not None else cleanup
        with pytest.raises(type(expected)) as raised:
            workspace.run("work", placement="jail")
        assert raised.value is expected
        diagnostic = expected._shepherd_interruption_diagnostic
        assert diagnostic["admission"] == "cleanup_pending"
        assert diagnostic["interrupt_type"] == type(expected).__name__
        assert diagnostic["admission_retry"] == "error._shepherd_interrupted_admission.close()"
        assert expected._shepherd_interrupted_admission is owners[0]
        if body is not None:
            assert expected.__cause__ is cleanup
            assert diagnostic["secondary_errors"] == [
                {"phase": "admission_cleanup", "type": type(cleanup).__name__, "message": str(cleanup)}
            ]
        recorded = workspace.runs.show(diagnostic["run_ref"])
        assert recorded.status == ("cancelled" if body is not None else "retained")
        assert recorded.terminalization.body_status == ("stopped" if body is not None else "completed")
        durable = (
            recorded.error["interruption"] if recorded.error else recorded.task_executions[0].metadata["interruption"]
        )
        assert durable["admission"] == "cleanup_pending"
        assert durable["admission_retry"] == diagnostic["admission_retry"]
        assert not workspace.mg.list_orphaned_operations()
        pending = False
        expected._shepherd_interrupted_admission.close()
        expected._shepherd_interrupted_admission.close()
        assert owners[0]._closed
        assert not owners[0]._snapshot._pins
        assert not owners[0]._snapshot._materializations


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("cleanup_kind", [OSError, SystemExit])
def test_materialization_unwind_preserves_interrupt_and_reports_completed_snapshot_cleanup(
    tmp_path, monkeypatch, kind, cleanup_kind
):
    primary = kind("original launch interruption")
    cleanup = cleanup_kind("private task removal failed")
    owners = []
    removals = []

    def launch(*_args, **_kwargs):
        raise primary

    with _value_workspace(tmp_path, monkeypatch) as workspace:
        admit = prepared_execution.admit_selected_task

        def admission(*args, **kwargs):
            admitted = admit(*args, **kwargs)
            owners.append(admitted)
            remove = admitted._snapshot._remove_materialization

            def removal(root):
                removals.append(root)
                if len(removals) == 1:
                    raise cleanup
                remove(root)

            monkeypatch.setattr(admitted._snapshot, "_remove_materialization", removal)
            return admitted

        monkeypatch.setattr(prepared_execution, "admit_selected_task", admission)
        monkeypatch.setattr(ExecutionCapability, "launch_confined", launch)
        with pytest.raises(kind) as raised:
            workspace.run("work", placement="jail")
        assert raised.value is primary
        assert primary._vcscore_interrupted_snapshot is owners[0]._snapshot
        assert owners[0]._closed
        assert not owners[0]._snapshot._materializations
        assert not owners[0]._snapshot._pins
        assert len(removals) == 2
        assert removals[0] == removals[1]
        diagnostic = primary._shepherd_interruption_diagnostic
        assert diagnostic["admission"] == "released"
        assert diagnostic["materialization_cleanup"] == "released"
        assert diagnostic["secondary_errors"] == [
            {"phase": "materialization_cleanup", "type": type(cleanup).__name__, "message": str(cleanup)}
        ]
        record = workspace.runs.show(diagnostic["run_ref"])
        assert record.status == "cancelled"
        assert record.terminalization.body_status == "stopped"
        assert record.error["interruption"]["secondary_errors"] == diagnostic["secondary_errors"]
        assert record.error["interruption"]["materialization_cleanup"] == "released"
        assert record.task_executions[0].metadata["materialization_cleanup"]["type"] == type(cleanup).__name__
        assert not workspace.mg.list_orphaned_operations()
        primary._vcscore_interrupted_snapshot.close()


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_real_prepared_child_host_only_sigterm_is_reaped_and_reopened(tmp_path):
    fixture = Path(__file__).resolve().parents[4] / "docs/readiness/evidence/prepared_interruption_witness.py"
    result = subprocess.run(
        [sys.executable, "-I", str(fixture), "--run", str(tmp_path / "native-workspace"), "--backend", "copy"],
        capture_output=True,
        text=True,
        timeout=240,
        check=True,
    )
    evidence = json.loads(result.stdout)
    assert evidence["caught_type"] == "KeyboardInterrupt"
    assert evidence["child_reaped"]
    assert evidence["child_absent"]
    assert evidence["separate_process_readback"]
    assert evidence["status"] == "cancelled"
    assert evidence["body_status"] == "stopped"


@pytest.mark.parametrize(
    ("kind", "cleanup_kind"),
    [
        (KeyboardInterrupt, OSError),
        (KeyboardInterrupt, KeyboardInterrupt),
        (KeyboardInterrupt, SystemExit),
        (SystemExit, OSError),
        (SystemExit, KeyboardInterrupt),
        (SystemExit, SystemExit),
        (ValueError, KeyboardInterrupt),
        (ValueError, SystemExit),
    ],
)
def test_failed_admission_validation_and_cleanup_keep_primary_and_owner(tmp_path, monkeypatch, kind, cleanup_kind):
    primary = kind("admission validation interrupted")
    cleanup = cleanup_kind("snapshot admission release failed")
    snapshots = []
    pending = True
    with _value_workspace(tmp_path, monkeypatch) as workspace:
        read_snapshot = VcsCore.read_binding_snapshot

        def snapshot(*args, **kwargs):
            owner = read_snapshot(*args, **kwargs)
            snapshots.append(owner)
            close = owner.close

            def release():
                if pending:
                    raise cleanup
                close()

            monkeypatch.setattr(owner, "close", release)
            return owner

        def validation(*args, **kwargs):
            raise primary

        monkeypatch.setattr(VcsCore, "read_binding_snapshot", snapshot)
        monkeypatch.setattr(prepared_execution, "validate_executable_artifact", validation)
        try:
            expected = primary if isinstance(primary, (KeyboardInterrupt, SystemExit)) else cleanup
            with pytest.raises(type(expected)) as raised:
                workspace.run("work", placement="jail")
        finally:
            pending = False
            for owner in snapshots:
                owner.close()
        caught = raised.value
        assert caught is expected
        assert caught._shepherd_interrupted_admission is snapshots[-1]
        diagnostic = caught._shepherd_interruption_diagnostic
        assert diagnostic["admission"] == "cleanup_pending"
        assert diagnostic["admission_retry"] == "error._shepherd_interrupted_admission.close()"
        recorded = workspace.runs.show("@latest")
        assert recorded.status == "cancelled"
        assert recorded.terminalization.body_status == "stopped"
        assert recorded.error["interruption"]["admission"] == "cleanup_pending"
        assert recorded.error["interruption"]["secondary_errors"] == diagnostic["secondary_errors"]
        assert not workspace.mg.list_orphaned_operations()
        caught._shepherd_interrupted_admission.close()


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("cleanup_kind", [OSError, SystemExit])
def test_snapshot_construction_interrupt_keeps_partial_owner(tmp_path, monkeypatch, kind, cleanup_kind):
    primary = kind("snapshot pin acquisition interrupted")
    cleanup = cleanup_kind("partial snapshot release failed")
    owners = []
    with _value_workspace(tmp_path, monkeypatch) as workspace:
        retain = BindingSnapshot._retain
        close = BindingSnapshot.close

        def interrupted_retain(owner, *args, **kwargs):
            retain(owner, *args, **kwargs)
            owners.append(owner)
            raise primary

        def failed_release(owner):
            raise cleanup

        try:
            with monkeypatch.context() as fault:
                fault.setattr(BindingSnapshot, "_retain", interrupted_retain)
                fault.setattr(BindingSnapshot, "close", failed_release)
                with pytest.raises(kind) as raised:
                    workspace.run("work", placement="jail")
        finally:
            for owner in owners:
                close(owner)
        caught = raised.value
        assert caught is primary
        diagnostic = caught._shepherd_interruption_diagnostic
        assert diagnostic["admission"] == "cleanup_pending"
        assert diagnostic["admission_retry"] == "error._shepherd_interrupted_admission.close()"
        assert caught._shepherd_interrupted_admission is owners[-1]
        assert workspace.runs.show("@latest").status == "cancelled"
        assert workspace.runs.show("@latest").error["interruption"]["admission"] == "cleanup_pending"
        assert not owners[-1]._pins
        caught._shepherd_interrupted_admission.close()


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_lost_reader_pin_create_receipt_does_not_leave_a_reader_ref(tmp_path, monkeypatch, kind):
    primary = kind("reader pin creation receipt interrupted")
    refs = []
    with _value_workspace(tmp_path, monkeypatch) as workspace:
        snapshot = workspace.mg.read_binding_snapshot((TASK_LEDGER_BINDING, TASK_ARTIFACT_BINDING))
        stores = [snapshot._manager.store(head.store_id) for head in snapshot._heads.values()]
        snapshot.close()

        class RepoProxy:
            def __init__(self, repository):
                self.repository = repository

            def __getattr__(self, attr):
                return getattr(self.repository, attr)

            def __getitem__(self, key):
                return self.repository[key]

            def create_reference(self, name, *args, **kwargs):
                result = self.repository.create_reference(name, *args, **kwargs)
                if name.startswith("refs/vcscore/readers/"):
                    refs.append((self.repository, name))
                    raise primary
                return result

        try:
            with monkeypatch.context() as fault:
                for store in stores:
                    fault.setattr(store, "_repo", RepoProxy(store.repo))
                with pytest.raises(kind) as raised:
                    workspace.run("work", placement="jail")
            assert raised.value is primary
            remaining = [ref for repo, ref in refs if repo.references.get(ref) is not None]
            assert not remaining
        finally:
            for repo, ref in refs:
                reference = repo.references.get(ref)
                if reference is not None:
                    reference.delete()
