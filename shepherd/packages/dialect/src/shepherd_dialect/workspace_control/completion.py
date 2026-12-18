"""Evidence shared by retained execution and explicit completion after process loss."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from shepherd2.schemas.execution import execution_id_for

from shepherd_dialect.trace import VCSCORE_DOMAIN
from shepherd_dialect.workspace_control.identities import RunRef
from shepherd_dialect.workspace_control.queries import get_run
from shepherd_dialect.workspace_control.run_ledger import (
    canonical_digest,
    resolve_run_seal,
    seal_owner_key,
    verified_arguments,
    verified_staging,
)
from shepherd_dialect.workspace_control.schemas import (
    RunRecord,
    RunRetainedCustody,
    TaskExecutionRecord,
    TraceRef,
)

if TYPE_CHECKING:
    from vcs_core.runtime_api import RetainedSeal, VcsCore
    from vcs_core.types import ScopeInfo, SealCandidateHandoff

    from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskLock
    from shepherd_dialect.workspace_control.schemas import ResolvedTask
    from shepherd_dialect.workspace_control.workspace import RunControlClient

JsonObject = dict[str, object]


@dataclass(frozen=True)
class RetainedCompletion:
    """The same verified inputs to publication on success and on restart."""

    handoff: SealCandidateHandoff
    parent: ScopeInfo
    runtime_operation: str | None


_SCHEMA = "shepherd.retained_execution.v1"


class _Projection(Protocol):
    def __call__(self, running: RunRecord, executions: tuple[TaskExecutionRecord, ...]) -> RunRecord: ...


def _completed_digest(record: RunRecord) -> str:
    # Exclude only fields published after the body returned. Custody, output,
    # runtime operation and trace are verified independently on replay.
    data = record.to_json()
    for field in (
        "status",
        "terminalization",
        "terminal_workspace_world_oid",
        "finished_at",
        "outputs",
    ):
        del data[field]
    data["operation_refs"] = replace(record.operation_refs, runtime_operation=None, trace_head=None).to_json()
    return canonical_digest(data)


def completion_evidence(running: RunRecord, projected: RunRecord) -> dict[str, object]:
    """Snapshot the actual execution before sealing. The digest binds the entire launch.

    The prepared lock is already in the running revision, and can be much larger
    than the remaining execution metadata. Do not duplicate it in scalar history.
    """
    (execution,) = projected.task_executions
    data = execution.to_json()
    del data["task_lock"]
    return {
        "schema": _SCHEMA,
        "run_start_revision": running.operation_refs.run_start_revision,
        "admission": canonical_digest(running.to_json()),
        "completed": _completed_digest(projected),
        "execution": data,
    }


def verify_completion(
    mg: VcsCore, record: RunRecord, seal: RetainedSeal, project: _Projection
) -> tuple[RunRecord, TaskExecutionRecord, RetainedCompletion]:
    """Recover only from a matching completed operation and the original admitted row."""
    evidence = seal.evidence
    start = evidence.get("run_start_revision")
    data = evidence.get("execution")
    if (
        evidence.get("schema") != _SCHEMA
        or not isinstance(start, str)
        or not start
        or not isinstance(data, dict)
        or "task_lock" in data
    ):
        raise ValueError("missing retained execution evidence")
    (root,) = record.task_resolutions
    execution = TaskExecutionRecord.from_json({**data, "task_lock": root.task_lock.to_json()})
    retained = seal.retained
    scope = {
        "scope_name": retained.scope_name,
        "scope_ref": retained.scope_ref,
        "scope_instance_id": retained.scope_instance_id,
        "world_id": seal.world_id,
    }
    if (
        execution.run_ref != record.run_ref
        or execution.resolution_id != root.resolution_id
        or execution.call_kind != "root_run"
        or execution.status != "completed"
        or execution.error is not None
        or not execution.started_at
        or not execution.finished_at
        or execution.metadata.get("execution_scope") != scope
        or execution.metadata.get("resolved_placement") != record.execution_evidence.resolved_placement
        or execution.metadata.get("launch_confined_attempted")
        is not (record.execution_evidence.resolved_placement == "jail")
    ):
        raise ValueError("retained execution disagrees with the admitted task or scope")
    if record.status == "running":
        running = replace(record, operation_refs=replace(record.operation_refs, run_start_revision=start))
        if record.operation_refs.run_start_revision is not None or canonical_digest(
            completion_evidence(running, project(running, (execution,)))
        ) != canonical_digest(evidence):
            raise ValueError("retained execution does not match the running revision")
    else:
        running = record
        if (
            record.status != "retained"
            or record.operation_refs.run_start_revision != start
            or record.operation_refs.runtime_operation != seal.runtime_operation
            or record.task_executions != (execution,)
            or canonical_digest(record.task_executions[0].to_json()) != canonical_digest(execution.to_json())
            or _completed_digest(record) != evidence.get("completed")
            or record.terminalization.retained_custody != RunRetainedCustody.from_retained_output(retained)
            or record.terminalization.output_publication_status != "published"
        ):
            raise ValueError("run is not a completed publication of this retained execution")

    args = verified_arguments(mg, record)
    descriptor = record.execution_evidence.execution_descriptor
    if descriptor and descriptor.get("provider") == "static":
        proposal = execution.metadata.get("proposal")
        payload = args["payload"]
        if (
            not isinstance(proposal, dict)
            or not isinstance(payload, dict)
            or canonical_digest({key: payload.get(key) for key in ("output_path", "content")})
            != canonical_digest(proposal)
        ):
            raise ValueError("text proposal disagrees with the original arguments")
        if record.status == "running":
            staged = verified_staging(mg, record, args)
            file = mg.read_retained_workspace_file(retained.scope_name, proposal["output_path"])
            if not file or file[0] != staged:
                raise ValueError("staged text disagrees with the retained file")

    handoff = mg.retained_workspace_handoff(retained.scope_name)
    return running, execution, RetainedCompletion(handoff, mg.ground, seal.runtime_operation)


def workspace_control_trace_ref(run_ref: str) -> TraceRef:
    """Address the terminal frontier of one exact execution."""
    return TraceRef(
        run_id=run_ref,
        execution_id=execution_id_for(f"workspace-control:{run_ref}:create"),
        frontier_id=f"frontier:workspace-control:{run_ref}:terminal",
    )


def run_trace_payload(
    *,
    run_ref: str,
    trace_ref: TraceRef,
    resolved: ResolvedTask | PreparedTaskLock,
    status: str,
    executions: tuple[TaskExecutionRecord, ...],
) -> JsonObject:
    """Build the same event for initial publication and exact replay."""
    proposal = next((row.metadata["proposal"] for row in executions if "proposal" in row.metadata), None)
    return {
        "trace_runtime": "shepherd.workspace_control.trace.v1",
        "trace_owner_id": f"task:{resolved.task_id}@{resolved.version}:{run_ref}",
        "frontier_id": trace_ref.frontier_id,
        "run_ref": run_ref,
        "identity_domain": VCSCORE_DOMAIN,
        "events": [
            {
                "id": f"{run_ref}:terminal",
                "kind": "run.lifecycle",
                **({"proposal": proposal} if proposal is not None else {}),
                "transition": status,
                "terminal_status": status,
                "task_id": resolved.task_id,
                "task_version": resolved.version,
                "artifact_digest": resolved.artifact_digest,
            }
        ],
        "causal_edges": [],
        "owner_paths": {f"task:{resolved.task_id}@{resolved.version}:{run_ref}": [f"{run_ref}:terminal"]},
    }


def output_publication_error(exc: BaseException, *, completion: RetainedCompletion) -> JsonObject:
    """Describe a failed projection while custody remains retained."""
    handoff = completion.handoff
    return {
        "type": type(exc).__name__,
        "message": str(exc),
        "stage": "output_publication",
        "phase": "run_output_descriptor",
        "retained_custody_ref": handoff.handoff_ref,
        "retained_output_world_oid": handoff.output_world_oid,
    }


def repair_seal(
    client: RunControlClient, run_ref: str, *, project: _Projection, cancel: bool = False, resume: bool = False
) -> JsonObject:
    """Inspect an exact run or explicitly finish its interrupted seal or publication."""
    from vcs_core.runtime_api import find_trace_revision, resolve_retained_seal, resolve_seal_handoff

    if cancel and resume:
        raise ValueError("Choose either cancellation or resumption.")
    current = get_run(client.mg, run_ref)
    if (
        current is None
        or current.run_ref != run_ref
        or len(current.task_resolutions) != 1
        or current.parent_run_ref
        or current.pending_effects
    ):
        raise ValueError("Use the full run ID of a single root execution without pending effects.")
    if cancel or current.status not in {"running", "retained"}:
        if resume:
            raise ValueError("Only retained output publication can be resumed.")
        return resolve_run_seal(client.mg, run_ref, cancel=cancel)
    root = current.task_resolutions[0]
    key = seal_owner_key(run_ref, root.resolution_id)
    if current.status == "running":
        pending = resolve_seal_handoff(client.mg, key=key, resume=resume)
        if pending is not None and not resume:
            return {
                "run_ref": run_ref,
                "status": current.status,
                "seal": {
                    "phase": "handoff",
                    "scope_ref": pending.scope_ref,
                    "scope_instance_id": pending.scope_instance_id,
                    "runtime_operation": pending.runtime_operation,
                    "discarded": False,
                },
            }
    seal = resolve_retained_seal(client.mg, key=key)
    if seal is None:
        if resume:
            raise ValueError("No verified retained proposal for this run. Inspect the seal before cancelling.")
        return resolve_run_seal(client.mg, run_ref, cancel=False)

    running, execution, completion = verify_completion(client.mg, current, seal, project)
    trace_ref = current.trace_ref
    if trace_ref is None or trace_ref != workspace_control_trace_ref(run_ref):
        raise ValueError("retained execution has no matching trace identity")
    payload = run_trace_payload(
        run_ref=run_ref, trace_ref=trace_ref, resolved=root.task_lock, status="retained", executions=(execution,)
    )
    trace = find_trace_revision(client.mg, run_ref=run_ref, payload=payload)
    if current.status == "retained":
        if (
            not trace
            or trace != current.operation_refs.trace_head
            or len(client.outputs(run_ref=RunRef(id=run_ref))) != 1
        ):
            raise ValueError("retained publication is incomplete or inconsistent")
    elif resume:
        current = client._complete_retained_run(
            running, completion, (root,), (execution,), recovering=current, existing_trace=trace
        )
    return {
        "run_ref": run_ref,
        "status": current.status,
        "seal": {
            "phase": "retained",
            "scope_ref": seal.retained.scope_ref,
            "scope_instance_id": seal.retained.scope_instance_id,
            "runtime_operation": seal.runtime_operation,
            "discarded": False,
        },
    }
