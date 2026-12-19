"""Caught retained-run interruption coordination and exact live cleanup ownership.

Internal dialect mechanism. Its callbacks keep execution, publication and error projection
with their existing owners; this module never changes grants or reconciles unrelated rows.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, NoReturn, NotRequired, Protocol, TypedDict

from vcs_core.runtime_api import BindingSnapshotCleanupError, VcsCore

from shepherd_dialect.workspace_control.errors import RunStartError
from shepherd_dialect.workspace_control.queries import get_run
from shepherd_dialect.workspace_control.run_ledger import utc_now as _utc_now
from shepherd_dialect.workspace_control.schemas import (
    RunEnforcement,
    RunExecutionEvidence,
    RunRecord,
    RunRetainedCustody,
    RunTerminalization,
    TaskExecutionRecord,
    TaskResolutionRecord,
)

if TYPE_CHECKING:
    from types import TracebackType

    from vcs_core.types import SealedExecutionOutcome

    from shepherd_dialect.workspace_control.prepared_execution import ExecutableTaskAdmission
    from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskLock

JsonObject = dict[str, object]


class _RunInterruptionDiagnostic(TypedDict):
    run_ref: str
    phase: str
    terminal_persistence: str
    admission: str
    secondary_errors: list[dict[str, str]]
    terminal_retry_owner: str
    terminal_retry_action: str
    admission_retry: NotRequired[str]
    execution_scope: NotRequired[dict[str, str]]
    diagnostic_persistence: NotRequired[str]
    interrupt_type: NotRequired[str]
    materialization_cleanup: NotRequired[str]
    runtime_lease_cleanup: NotRequired[str]
    runtime_lease_retry: NotRequired[str]
    diagnostic_retry_owner: NotRequired[str]
    diagnostic_retry_action: NotRequired[str]


@dataclass
class _RetainedRunProgress:
    metadata: dict[str, object] = field(default_factory=dict)
    executions: tuple[TaskExecutionRecord, ...] = ()
    runtime_requested: bool = False
    admission: ExecutableTaskAdmission | None = None
    admission_cleanup_error: BaseException | None = None
    admission_released: bool = False


class _NucleusRunExecutionError(Exception):
    """Internal wrapper preserving diagnostics collected before runtime failure."""

    def __init__(
        self,
        cause: BaseException,
        *,
        task_resolutions: tuple[TaskResolutionRecord, ...],
        task_executions: tuple[TaskExecutionRecord, ...],
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.task_resolutions = task_resolutions
        self.task_executions = task_executions


class _NucleusRetainedRunExecutionError(_NucleusRunExecutionError):
    """Retained-output runtime wrapper failure."""


class _NucleusAuthorityRunExecutionError(_NucleusRunExecutionError):
    """Authority-terminalized runtime wrapper failure."""


def enter_retained_admission(
    mg: VcsCore, stack: ExitStack, lock: PreparedTaskLock, progress: _RetainedRunProgress
) -> ExecutableTaskAdmission:
    """Keep the exact admitted owner and the outcome of its registered cleanup callback."""
    from shepherd_dialect.workspace_control.prepared_execution import admit_selected_task

    admission = admit_selected_task(mg, lock.task_id, lock.version, expected_lock=lock)
    progress.admission = admission

    def release(exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        try:
            admission.__exit__(exc_type, exc, tb)
        except BaseException as cleanup:
            progress.admission_cleanup_error = cleanup
            raise
        progress.admission_released = True

    stack.push(release)
    return admission.__enter__()


class _Execution(Protocol):
    def __call__(
        self, *, admission_stack: ExitStack, progress: _RetainedRunProgress
    ) -> tuple[SealedExecutionOutcome, tuple[TaskResolutionRecord, ...], tuple[TaskExecutionRecord, ...]]: ...


class _SuccessPublication(Protocol):
    def __call__(
        self,
        *,
        sealed_execution: SealedExecutionOutcome,
        completed_resolutions: tuple[TaskResolutionRecord, ...],
        task_executions: tuple[TaskExecutionRecord, ...],
    ) -> RunRecord: ...


class _FailurePublication(Protocol):
    def __call__(
        self,
        cause: BaseException,
        *,
        task_resolutions: tuple[TaskResolutionRecord, ...] | None = None,
        task_executions: tuple[TaskExecutionRecord, ...] | None = None,
    ) -> NoReturn: ...


class _EnforcementProjection(Protocol):
    def __call__(self, executions: tuple[TaskExecutionRecord, ...], *, fallback: RunEnforcement) -> RunEnforcement: ...


@dataclass
class _RetainedRunInterruption:
    mg: VcsCore
    _publish_record: Callable[[RunRecord], object]
    _publish_terminal_record: Callable[[RunRecord], RunRecord]
    _exception_error_evidence: Callable[[BaseException], JsonObject]
    _run_enforcement_for_task_executions: _EnforcementProjection
    _run_execution_evidence_for_task_executions: Callable[
        [RunExecutionEvidence, tuple[TaskExecutionRecord, ...]], RunExecutionEvidence
    ]
    _failed_task_execution_record: Callable[[TaskExecutionRecord, BaseException], TaskExecutionRecord]

    def publish_running(self, running: RunRecord, *, publish: Callable[[RunRecord], str]) -> RunRecord:
        try:
            run_start_revision = publish(running)
        except (KeyboardInterrupt, SystemExit) as exc:
            # A lost start receipt may follow a committed row; only exact readback proves publication.
            start_diagnostic = self._interruption_diagnostic(running, "running_publication")
            start_diagnostic["admission"] = "released"
            start_terminal = None
            try:
                recorded = get_run(self.mg, running.run_ref)
                if recorded is not None:
                    start_terminal = self._interrupted_execution_record(recorded, exc, start_diagnostic, (), ())
                    self._publish_interruption_record(exc, start_terminal, start_diagnostic)
                    self._attach_interruption_diagnostic(exc, start_terminal, start_diagnostic)
            except BaseException as read_exc:  # noqa: BLE001 - do not invent a row when publication cannot be proved.
                self._add_interruption_secondary(start_diagnostic, "running_readback", read_exc)
                start_diagnostic["terminal_retry_owner"] = "shepherd_dialect.workspace_control.run_ledger.get_run"
                start_diagnostic["terminal_retry_action"] = (
                    "read the exact run_ref before deciding whether a row was published"
                )
                self._attach_interruption_diagnostic(exc, start_terminal, start_diagnostic)
            raise
        return replace(running, operation_refs=replace(running.operation_refs, run_start_revision=run_start_revision))

    def run(
        self,
        running: RunRecord,
        *,
        execute: _Execution,
        publish_success: _SuccessPublication,
        publish_failure: _FailurePublication,
    ) -> RunRecord:
        run_ref = running.run_ref
        # Publish the actual body/world outcome before fallible reader-custody cleanup.
        # A release failure must not turn an already sealed output into a discarded run.
        interruption: KeyboardInterrupt | SystemExit | None = None
        interrupted_terminal: RunRecord | None = None
        diagnostic: _RunInterruptionDiagnostic | None = None
        progress = _RetainedRunProgress()
        try:
            with ExitStack() as admission_stack:
                try:
                    sealed_execution, completed_resolutions, task_executions = execute(
                        admission_stack=admission_stack, progress=progress
                    )
                except _NucleusRetainedRunExecutionError as exc:
                    if isinstance(exc.cause, (KeyboardInterrupt, SystemExit)):
                        interruption = exc.cause
                        diagnostic = self._interruption_diagnostic(running, "execution")
                        interrupted_terminal = self._interrupted_execution_record(
                            running, interruption, diagnostic, exc.task_resolutions, exc.task_executions
                        )
                        self._publish_interruption_record(interruption, interrupted_terminal, diagnostic)
                        raise interruption from interruption.__cause__
                    publish_failure(
                        exc.cause,
                        task_resolutions=exc.task_resolutions,
                        task_executions=exc.task_executions,
                    )
                except Exception as exc:  # noqa: BLE001 - terminalize arbitrary task/runtime failures.
                    publish_failure(exc)
                except (KeyboardInterrupt, SystemExit) as exc:
                    interruption = exc
                    diagnostic = self._interruption_diagnostic(
                        running, "execution" if progress.runtime_requested else "admission"
                    )
                    executions = tuple(
                        self._failed_task_execution_record(replace(row, metadata=dict(progress.metadata)), exc)
                        for row in progress.executions
                    )
                    interrupted_terminal = self._interrupted_execution_record(running, exc, diagnostic, (), executions)
                    self._publish_interruption_record(exc, interrupted_terminal, diagnostic)
                    raise

                try:
                    interrupted_terminal = publish_success(
                        sealed_execution=sealed_execution,
                        completed_resolutions=completed_resolutions,
                        task_executions=task_executions,
                    )
                    return interrupted_terminal  # noqa: RET504 - retain the published row if admission cleanup interrupts.
                except (KeyboardInterrupt, SystemExit) as exc:
                    interruption = exc
                    diagnostic = self._interruption_diagnostic(
                        running, exc.__dict__.get("_shepherd_interrupted_phase", "output_publication")
                    )
                    interrupted_terminal = exc.__dict__["_shepherd_interrupted_terminal_record"]
                    self._publish_interruption_record(exc, interrupted_terminal, diagnostic)
                    raise
        except BindingSnapshotCleanupError as exc:
            if interruption is not None and diagnostic is not None:
                diagnostic["admission"] = "cleanup_pending"
                self._add_interruption_secondary(diagnostic, "admission_cleanup", exc)
                diagnostic["admission_retry"] = "error.__cause__.snapshot.close()"
                self._publish_interruption_record(interruption, interrupted_terminal, diagnostic)
                self._attach_interruption_diagnostic(interruption, interrupted_terminal, diagnostic)
                raise interruption from exc
            raise RunStartError(
                f"run {run_ref} admission cleanup failed; inspect the recorded run outcome; "
                "retry the retained cleanup owner via error.__cause__.snapshot.close()"
            ) from exc
        except Exception as exc:
            if interruption is None or diagnostic is None:
                raise
            diagnostic["admission"] = "cleanup_pending"
            self._add_interruption_secondary(diagnostic, "admission_cleanup", exc)
            interruption.__dict__["_shepherd_interrupted_admission"] = progress.admission
            diagnostic["admission_retry"] = "error._shepherd_interrupted_admission.close()"
            self._publish_interruption_record(interruption, interrupted_terminal, diagnostic)
            self._attach_interruption_diagnostic(interruption, interrupted_terminal, diagnostic)
            raise interruption from exc
        except (KeyboardInterrupt, SystemExit) as exc:
            if interruption is None:
                # A cleanup interrupt after publication must preserve the completed body.
                interruption = exc
                diagnostic = self._interruption_diagnostic(running, "admission_cleanup")
                diagnostic["admission"] = "cleanup_pending"
            else:
                assert diagnostic is not None
                diagnostic["admission"] = (
                    "released" if progress.admission is None or progress.admission_released else "cleanup_pending"
                )
            receipt_observation = interruption.__dict__.get("_vcscore_snapshot_receipt_observation")
            if isinstance(receipt_observation, dict):
                diagnostic["secondary_errors"].append(receipt_observation)
            snapshot_cleanup = interruption.__dict__.get("_vcscore_binding_snapshot_cleanup")
            if snapshot_cleanup is not None:
                diagnostic["admission"] = "cleanup_pending"
                diagnostic["secondary_errors"].append(
                    {
                        "phase": "admission_acquisition_cleanup",
                        "type": snapshot_cleanup["type"],
                        "message": snapshot_cleanup["message"],
                    }
                )
                interruption.__dict__["_shepherd_interrupted_admission"] = interruption.__dict__[
                    "_vcscore_interrupted_snapshot"
                ]
                diagnostic["admission_retry"] = "error._shepherd_interrupted_admission.close()"
            failed_snapshot = interruption.__dict__.get("_shepherd_admission_cleanup_snapshot")
            if failed_snapshot is not None:
                diagnostic["admission"] = "cleanup_pending"
                phase, secondary = interruption.__dict__["_shepherd_admission_cleanup_secondary"]
                self._add_interruption_secondary(diagnostic, phase, secondary)
                interruption.__dict__["_shepherd_interrupted_admission"] = failed_snapshot
                diagnostic["admission_retry"] = "error._shepherd_interrupted_admission.close()"
            if progress.admission is not None and not progress.admission_released:
                if exc is not interruption:
                    self._add_interruption_secondary(diagnostic, "admission_cleanup", exc)
                interruption.__dict__["_shepherd_interrupted_admission"] = progress.admission
                diagnostic["admission_retry"] = "error._shepherd_interrupted_admission.close()"
            if "materialization_cleanup" in diagnostic and diagnostic["admission"] == "released":
                diagnostic["materialization_cleanup"] = "released"
            self._publish_interruption_record(interruption, interrupted_terminal, diagnostic)
            self._attach_interruption_diagnostic(interruption, interrupted_terminal, diagnostic)
            if exc is not interruption:
                raise interruption from exc
            raise

    @staticmethod
    def _interruption_diagnostic(running: RunRecord, phase: str) -> _RunInterruptionDiagnostic:
        return {
            "run_ref": running.run_ref,
            "phase": phase,
            "terminal_persistence": "pending",
            "admission": "cleanup_pending",
            "secondary_errors": [],
            "terminal_retry_owner": "shepherd_dialect.workspace_control.run_ledger.publish_terminal_run_record",
            "terminal_retry_action": "publish_terminal_run_record(workspace.mg, error._shepherd_interrupted_terminal_record)",
        }

    @staticmethod
    def _add_interruption_secondary(diagnostic: _RunInterruptionDiagnostic, phase: str, exc: BaseException) -> None:
        diagnostic["secondary_errors"].append({"phase": phase, "type": type(exc).__name__, "message": str(exc)})

    @staticmethod
    def _attach_interruption_diagnostic(
        interruption: BaseException, terminal: RunRecord | None, diagnostic: _RunInterruptionDiagnostic
    ) -> None:
        # Keep the exact retry row on the live exception, never in printed notes (it may carry values).
        interruption.__dict__.setdefault("_shepherd_interrupted_terminal_record", terminal)
        interruption.__dict__["_shepherd_interruption_diagnostic"] = dict(diagnostic)
        interruption.add_note("Shepherd interruption: " + json.dumps(diagnostic, sort_keys=True))

    def _interrupted_execution_record(
        self,
        running: RunRecord,
        interruption: BaseException,
        diagnostic: _RunInterruptionDiagnostic,
        resolutions: tuple[TaskResolutionRecord, ...],
        executions: tuple[TaskExecutionRecord, ...],
    ) -> RunRecord | None:
        custody: RunRetainedCustody | None = None
        world_disposition: Literal["none", "discarded", "retained"] = "none"
        runtime_cleanup = interruption.__dict__.get("_vcscore_runtime_lease_cleanup")
        if isinstance(runtime_cleanup, Mapping):
            diagnostic["runtime_lease_cleanup"] = str(runtime_cleanup["state"])
            diagnostic["secondary_errors"].extend(runtime_cleanup["secondary_errors"])
            if runtime_cleanup["state"] == "cleanup_pending":
                diagnostic["runtime_lease_retry"] = "error._vcscore_interrupted_runtime_lease.close()"
        materialization = interruption.__dict__.get("_vcscore_materialization_cleanup")
        if isinstance(materialization, Mapping):
            diagnostic["materialization_cleanup"] = "cleanup_pending"
            cleanup_type = materialization.get("type")
            cleanup_message = materialization.get("message")
            if isinstance(cleanup_type, str) and isinstance(cleanup_message, str):
                diagnostic["secondary_errors"].append(
                    {"phase": "materialization_cleanup", "type": cleanup_type, "message": cleanup_message}
                )
        try:
            if executions:
                identity = executions[-1].metadata.get("execution_scope")
                if not isinstance(identity, Mapping):
                    raise RuntimeError("issued execution scope was not observed; world disposition remains unresolved")
                scope_identity: dict[str, str] = {}
                for field_name in ("scope_ref", "scope_name", "scope_instance_id", "world_id"):
                    value = identity.get(field_name)
                    if not isinstance(value, str) or not value:
                        raise RuntimeError("issued execution scope identity is incomplete")
                    scope_identity[field_name] = value
                diagnostic["execution_scope"] = scope_identity
                scope = self.mg.lookup_scope(scope_identity["scope_name"])
                retained = tuple(
                    row
                    for row in self.mg.list_retained_outputs(binding="workspace")
                    if row.scope_ref == scope_identity["scope_ref"]
                    and row.scope_instance_id == scope_identity["scope_instance_id"]
                )
                if retained:
                    if len(retained) != 1 or retained[0].state != "unconsumed":
                        raise RuntimeError("interrupted execution custody is not one valid unconsumed output")
                    custody = RunRetainedCustody.from_retained_output(retained[0])
                    world_disposition = "retained"
                    executions = tuple(replace(row, status="completed", error=None) for row in executions)
                elif scope is None:
                    world_disposition = "discarded"
                else:
                    raise RuntimeError("interrupted execution scope remains present; discard is not proved")
        except BaseException as exc:  # noqa: BLE001 - preserve the primary interrupt if observation also fails.
            self._add_interruption_secondary(diagnostic, "world_disposition", exc)
            diagnostic["terminal_retry_owner"] = "VcsCore.lookup_scope / VcsCore.list_retained_outputs"
            diagnostic["terminal_retry_action"] = "inspect the exact execution scope through VcsCore before retrying"
            interruption.__dict__["_shepherd_interrupted_unresolved_record"] = replace(
                running,
                task_executions=executions,
                task_resolutions=resolutions or running.task_resolutions,
                enforcement=self._run_enforcement_for_task_executions(executions, fallback=running.enforcement),
                execution_evidence=self._run_execution_evidence_for_task_executions(
                    running.execution_evidence, executions
                ),
            )
            return None
        return replace(
            running,
            status="retained" if custody is not None else "cancelled",
            finished_at=_utc_now(),
            error=None if custody is not None else self._exception_error_evidence(interruption),
            enforcement=self._run_enforcement_for_task_executions(executions, fallback=running.enforcement),
            execution_evidence=self._run_execution_evidence_for_task_executions(running.execution_evidence, executions),
            task_resolutions=resolutions or running.task_resolutions,
            task_executions=executions,
            terminal_workspace_world_oid=None if custody is None else custody.output_world_oid,
            terminalization=RunTerminalization(
                body_status="stopped" if custody is None else "completed",
                world_disposition=world_disposition,
                output_publication_status="not_applicable" if custody is None else "pending",
                retained_custody=custody,
            ),
        )

    def _publish_interruption_record(
        self, interruption: BaseException, terminal: RunRecord | None, diagnostic: _RunInterruptionDiagnostic
    ) -> None:
        diagnostic["interrupt_type"] = type(interruption).__name__
        if terminal is None:
            # Preserve the exact unresolved run's diagnostic without inventing a terminal outcome.
            try:
                running = interruption.__dict__.get("_shepherd_interrupted_unresolved_record")
                if running is not None:
                    self._publish_record(
                        self._run_with_interruption_diagnostic(
                            running, interruption, {**diagnostic, "diagnostic_persistence": "persisted"}
                        )
                    )
                    diagnostic["diagnostic_persistence"] = "persisted"
            except BaseException as exc:  # noqa: BLE001 - the original interrupt stays primary.
                self._add_interruption_secondary(diagnostic, "diagnostic_publication", exc)
                diagnostic["diagnostic_persistence"] = "pending"
            return
        # In a persisted row the write itself witnesses persistence; caller diagnostics are updated below.
        target = self._run_with_interruption_diagnostic(
            terminal, interruption, {**diagnostic, "terminal_persistence": "persisted"}
        )
        interruption.__dict__["_shepherd_interrupted_terminal_record"] = target
        recorded = None
        try:
            self._publish_terminal_record(target)
        except BaseException as exc:  # noqa: BLE001 - preserve the original interrupt and every storage diagnostic.
            self._add_interruption_secondary(diagnostic, "terminal_publication", exc)
            diagnostic["terminal_persistence"] = "pending"
            try:
                recorded = get_run(self.mg, terminal.run_ref)
                if (
                    recorded is not None
                    and recorded.status == terminal.status
                    and recorded.terminalization == terminal.terminalization
                ):
                    diagnostic["terminal_persistence"] = "persisted"
            except BaseException as read_exc:  # noqa: BLE001 - failed readback cannot prove a completed write.
                self._add_interruption_secondary(diagnostic, "terminal_readback", read_exc)
        else:
            diagnostic["terminal_persistence"] = "persisted"
            try:
                recorded = get_run(self.mg, terminal.run_ref)
            except BaseException as exc:  # noqa: BLE001 - a successful terminal receipt still proves that write.
                self._add_interruption_secondary(diagnostic, "diagnostic_readback", exc)
                diagnostic["diagnostic_persistence"] = "pending"
        if (
            recorded is not None
            and recorded.status == terminal.status
            and recorded.terminalization == terminal.terminalization
        ):
            self._bank_current_interruption_diagnostic(interruption, recorded, diagnostic)
        interruption.__dict__["_shepherd_interrupted_terminal_record"] = self._run_with_interruption_diagnostic(
            terminal, interruption, diagnostic
        )

    def _bank_current_interruption_diagnostic(
        self, interruption: BaseException, recorded: RunRecord, diagnostic: _RunInterruptionDiagnostic
    ) -> None:
        # Terminal publication preserves existing children. A diagnostic refresh must retain
        # that exact current row while changing only its interruption evidence.
        target = self._run_with_interruption_diagnostic(recorded, interruption, diagnostic)
        if target == recorded:
            return
        diagnostic["diagnostic_retry_owner"] = "shepherd_dialect.workspace_control.run_ledger.publish_run_record"
        diagnostic["diagnostic_retry_action"] = (
            "publish_run_record(workspace.mg, error._shepherd_interrupted_diagnostic_record)"
        )
        target = self._run_with_interruption_diagnostic(
            recorded, interruption, {**diagnostic, "diagnostic_persistence": "persisted"}
        )
        interruption.__dict__["_shepherd_interrupted_diagnostic_record"] = target
        try:
            self._publish_record(target)
        except BaseException as exc:  # noqa: BLE001 - a diagnostic write must not replace the caught interrupt.
            self._add_interruption_secondary(diagnostic, "diagnostic_publication", exc)
            diagnostic["diagnostic_persistence"] = "pending"
        else:
            diagnostic["diagnostic_persistence"] = "persisted"

    def _run_with_interruption_diagnostic(
        self, record: RunRecord, interruption: BaseException, diagnostic: _RunInterruptionDiagnostic
    ) -> RunRecord:
        if record.status == "running" or record.terminalization.body_status == "completed":
            return replace(
                record,
                task_executions=tuple(
                    replace(execution, metadata={**execution.metadata, "interruption": dict(diagnostic)})
                    for execution in record.task_executions
                ),
            )
        return replace(record, error={**self._exception_error_evidence(interruption), "interruption": dict(diagnostic)})
