"""Workspace-control facade; importing value modules does not initialize execution.

Exports resolve to their canonical owners on demand. Type checkers see the same
explicit imports; no registration, storage or runtime is loaded merely to decode
an inert contract. Accessing an execution export still loads its ordinary owner.
"""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import Annotated as May

    from shepherd_dialect.workspace_control._grant_values import GitRepoGrant, ReadOnly, ReadWrite, TaskRepo
    from shepherd_dialect.workspace_control.agent_spec import AgentSpec, agent
    from shepherd_dialect.workspace_control.authority_read_model import (
        RunAuthority,
        RunOutputSettlementEvidence,
        RunOutputSettlementPolicy,
    )
    from shepherd_dialect.workspace_control.changesets import Changeset, ChangesetStat
    from shepherd_dialect.workspace_control.drivers import (
        LedgerWriteAuthority,
        ShepherdRunLedgerDriver,
        ShepherdTaskArtifactDriver,
        ShepherdTaskLedgerDriver,
    )
    from shepherd_dialect.workspace_control.edit_source import FROM_CHECKOUT
    from shepherd_dialect.workspace_control.errors import (
        RunStartError,
        TaskNotFoundError,
        TaskRegistrationError,
        WorkspaceControlError,
    )
    from shepherd_dialect.workspace_control.flow_context import (
        FLOW_RUN_SCHEMA,
        FLOW_SCHEMA,
        FLOW_TRACE_SCHEMA,
    )
    from shepherd_dialect.workspace_control.flows import (
        Flow,
        FlowControlClient,
    )
    from shepherd_dialect.workspace_control.identities import (
        TASK_REF_SCHEMA,
        WORKSPACE_REF_SCHEMA,
        RunRef,
        TaskRef,
        WorkspaceRef,
    )
    from shepherd_dialect.workspace_control.input_refs import (
        RUN_ARGS_SCHEMA,
        RUN_ARTIFACT_INPUT_SCHEMA,
        RunArtifactInputRef,
        RunOutputArtifact,
    )
    from shepherd_dialect.workspace_control.ledger_contracts import (
        RUN_LEDGER_BINDING,
        RUN_LEDGER_SCHEMA,
        TASK_ARTIFACT_BINDING,
        TASK_LEDGER_BINDING,
    )
    from shepherd_dialect.workspace_control.output_transition import (
        RetainedWorkspaceOutputPublicationError,
    )
    from shepherd_dialect.workspace_control.outputs import (
        DescriptorResolver,
        RunOutputPublicationDraft,
        RunOutputResolutionError,
        RunOutputResolver,
        TraceDescriptorNotResolvedError,
        run_output_publication_from_seal_handoff,
    )
    from shepherd_dialect.workspace_control.queries import (
        TASK_ARTIFACT_SCHEMA,
        TASK_LEDGER_SCHEMA,
        TraceNotMaterializedError,
        get_run,
        get_run_args,
        get_task,
        list_runs,
        list_tasks,
        outputs_for_exact_run,
        outputs_for_run,
        read_run_ledger_payload,
        read_task_ledger_payload,
        resolve_run_selector,
        resolve_task,
        run_output_citations,
        run_output_citations_for_exact_run,
        run_vcscore_projection,
        show_run,
        trace_run,
    )
    from shepherd_dialect.workspace_control.run_handles import WorkspaceRun
    from shepherd_dialect.workspace_control.run_outputs import RunOutput
    from shepherd_dialect.workspace_control.schemas import (
        DeclaredTaskDependency,
        PendingEffectRef,
        ResolvedTask,
        ResolvedTaskGraph,
        RunAuthorityContext,
        RunExecutionEvidence,
        RunLaunchContext,
        RunOperationRefs,
        RunOutputCitationRef,
        RunRecord,
        RunRetainedCustody,
        RunSummary,
        RunTerminalization,
        TaskArtifactLock,
        TaskDefinitionVersion,
        TaskDependencyLock,
        TaskExecutionRecord,
        TaskResolutionRecord,
        TaskSummary,
        TraceRef,
        run_can_produce_source_identity,
        run_has_published_workspace_output,
        run_published_workspace_output,
        run_trace_terminal_status,
        run_workspace_output_world_oid,
    )
    from shepherd_dialect.workspace_control.task_handles import WorkspaceTask
    from shepherd_dialect.workspace_control.task_schemas import TaskArtifactRef
    from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace


_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentSpec": ("shepherd_dialect.workspace_control.agent_spec", "AgentSpec"),
    "agent": ("shepherd_dialect.workspace_control.agent_spec", "agent"),
    "TaskRepo": ("shepherd_dialect.workspace_control._grant_values", "TaskRepo"),
    "Changeset": ("shepherd_dialect.workspace_control.changesets", "Changeset"),
    "ChangesetStat": ("shepherd_dialect.workspace_control.changesets", "ChangesetStat"),
    "DeclaredTaskDependency": ("shepherd_dialect.workspace_control.schemas", "DeclaredTaskDependency"),
    "DescriptorResolver": ("shepherd_dialect.workspace_control.outputs", "DescriptorResolver"),
    "FLOW_RUN_SCHEMA": ("shepherd_dialect.workspace_control.flow_context", "FLOW_RUN_SCHEMA"),
    "FLOW_SCHEMA": ("shepherd_dialect.workspace_control.flow_context", "FLOW_SCHEMA"),
    "FLOW_TRACE_SCHEMA": ("shepherd_dialect.workspace_control.flow_context", "FLOW_TRACE_SCHEMA"),
    "FROM_CHECKOUT": ("shepherd_dialect.workspace_control.edit_source", "FROM_CHECKOUT"),
    "Flow": ("shepherd_dialect.workspace_control.flows", "Flow"),
    "FlowControlClient": ("shepherd_dialect.workspace_control.flows", "FlowControlClient"),
    "GitRepoGrant": ("shepherd_dialect.workspace_control.authority", "GitRepoGrant"),
    "LedgerWriteAuthority": ("shepherd_dialect.workspace_control.drivers", "LedgerWriteAuthority"),
    "May": ("shepherd_dialect.workspace_control.authority", "May"),
    "PendingEffectRef": ("shepherd_dialect.workspace_control.schemas", "PendingEffectRef"),
    "RUN_ARGS_SCHEMA": ("shepherd_dialect.workspace_control.input_refs", "RUN_ARGS_SCHEMA"),
    "RUN_ARTIFACT_INPUT_SCHEMA": ("shepherd_dialect.workspace_control.input_refs", "RUN_ARTIFACT_INPUT_SCHEMA"),
    "RUN_LEDGER_BINDING": ("shepherd_dialect.workspace_control.queries", "RUN_LEDGER_BINDING"),
    "RUN_LEDGER_SCHEMA": ("shepherd_dialect.workspace_control.queries", "RUN_LEDGER_SCHEMA"),
    "ReadOnly": ("shepherd_dialect.workspace_control.authority", "ReadOnly"),
    "ReadWrite": ("shepherd_dialect.workspace_control.authority", "ReadWrite"),
    "ResolvedTask": ("shepherd_dialect.workspace_control.schemas", "ResolvedTask"),
    "ResolvedTaskGraph": ("shepherd_dialect.workspace_control.schemas", "ResolvedTaskGraph"),
    "RetainedWorkspaceOutputPublicationError": (
        "shepherd_dialect.workspace_control.output_transition",
        "RetainedWorkspaceOutputPublicationError",
    ),
    "RunArtifactInputRef": ("shepherd_dialect.workspace_control.input_refs", "RunArtifactInputRef"),
    "RunAuthority": ("shepherd_dialect.workspace_control.authority_read_model", "RunAuthority"),
    "RunAuthorityContext": ("shepherd_dialect.workspace_control.schemas", "RunAuthorityContext"),
    "RunExecutionEvidence": ("shepherd_dialect.workspace_control.schemas", "RunExecutionEvidence"),
    "RunLaunchContext": ("shepherd_dialect.workspace_control.schemas", "RunLaunchContext"),
    "RunOperationRefs": ("shepherd_dialect.workspace_control.schemas", "RunOperationRefs"),
    "RunOutput": ("shepherd_dialect.workspace_control.run_outputs", "RunOutput"),
    "RunOutputArtifact": ("shepherd_dialect.workspace_control.input_refs", "RunOutputArtifact"),
    "RunOutputCitationRef": ("shepherd_dialect.workspace_control.schemas", "RunOutputCitationRef"),
    "RunOutputPublicationDraft": ("shepherd_dialect.workspace_control.outputs", "RunOutputPublicationDraft"),
    "RunOutputResolutionError": ("shepherd_dialect.workspace_control.outputs", "RunOutputResolutionError"),
    "RunOutputResolver": ("shepherd_dialect.workspace_control.outputs", "RunOutputResolver"),
    "RunOutputSettlementEvidence": (
        "shepherd_dialect.workspace_control.authority_read_model",
        "RunOutputSettlementEvidence",
    ),
    "RunOutputSettlementPolicy": (
        "shepherd_dialect.workspace_control.authority_read_model",
        "RunOutputSettlementPolicy",
    ),
    "RunRecord": ("shepherd_dialect.workspace_control.schemas", "RunRecord"),
    "RunRef": ("shepherd_dialect.workspace_control.identities", "RunRef"),
    "RunRetainedCustody": ("shepherd_dialect.workspace_control.schemas", "RunRetainedCustody"),
    "RunStartError": ("shepherd_dialect.workspace_control.workspace", "RunStartError"),
    "RunSummary": ("shepherd_dialect.workspace_control.schemas", "RunSummary"),
    "RunTerminalization": ("shepherd_dialect.workspace_control.schemas", "RunTerminalization"),
    "ShepherdRunLedgerDriver": ("shepherd_dialect.workspace_control.drivers", "ShepherdRunLedgerDriver"),
    "ShepherdTaskArtifactDriver": ("shepherd_dialect.workspace_control.drivers", "ShepherdTaskArtifactDriver"),
    "ShepherdTaskLedgerDriver": ("shepherd_dialect.workspace_control.drivers", "ShepherdTaskLedgerDriver"),
    "ShepherdWorkspace": ("shepherd_dialect.workspace_control.workspace", "ShepherdWorkspace"),
    "TASK_ARTIFACT_BINDING": ("shepherd_dialect.workspace_control.queries", "TASK_ARTIFACT_BINDING"),
    "TASK_ARTIFACT_SCHEMA": ("shepherd_dialect.workspace_control.queries", "TASK_ARTIFACT_SCHEMA"),
    "TASK_LEDGER_BINDING": ("shepherd_dialect.workspace_control.queries", "TASK_LEDGER_BINDING"),
    "TASK_LEDGER_SCHEMA": ("shepherd_dialect.workspace_control.queries", "TASK_LEDGER_SCHEMA"),
    "TASK_REF_SCHEMA": ("shepherd_dialect.workspace_control.identities", "TASK_REF_SCHEMA"),
    "TaskArtifactLock": ("shepherd_dialect.workspace_control.schemas", "TaskArtifactLock"),
    "TaskArtifactRef": ("shepherd_dialect.workspace_control.schemas", "TaskArtifactRef"),
    "TaskDefinitionVersion": ("shepherd_dialect.workspace_control.schemas", "TaskDefinitionVersion"),
    "TaskDependencyLock": ("shepherd_dialect.workspace_control.schemas", "TaskDependencyLock"),
    "TaskExecutionRecord": ("shepherd_dialect.workspace_control.schemas", "TaskExecutionRecord"),
    "TaskNotFoundError": ("shepherd_dialect.workspace_control.workspace", "TaskNotFoundError"),
    "TaskRef": ("shepherd_dialect.workspace_control.identities", "TaskRef"),
    "TaskRegistrationError": ("shepherd_dialect.workspace_control.workspace", "TaskRegistrationError"),
    "TaskResolutionRecord": ("shepherd_dialect.workspace_control.schemas", "TaskResolutionRecord"),
    "TaskSummary": ("shepherd_dialect.workspace_control.schemas", "TaskSummary"),
    "TraceDescriptorNotResolvedError": (
        "shepherd_dialect.workspace_control.outputs",
        "TraceDescriptorNotResolvedError",
    ),
    "TraceNotMaterializedError": ("shepherd_dialect.workspace_control.queries", "TraceNotMaterializedError"),
    "TraceRef": ("shepherd_dialect.workspace_control.schemas", "TraceRef"),
    "WORKSPACE_REF_SCHEMA": ("shepherd_dialect.workspace_control.identities", "WORKSPACE_REF_SCHEMA"),
    "WorkspaceControlError": ("shepherd_dialect.workspace_control.errors", "WorkspaceControlError"),
    "WorkspaceRef": ("shepherd_dialect.workspace_control.identities", "WorkspaceRef"),
    "WorkspaceRun": ("shepherd_dialect.workspace_control.run_handles", "WorkspaceRun"),
    "WorkspaceTask": ("shepherd_dialect.workspace_control.task_handles", "WorkspaceTask"),
    "get_run": ("shepherd_dialect.workspace_control.queries", "get_run"),
    "get_run_args": ("shepherd_dialect.workspace_control.queries", "get_run_args"),
    "get_task": ("shepherd_dialect.workspace_control.queries", "get_task"),
    "list_runs": ("shepherd_dialect.workspace_control.queries", "list_runs"),
    "list_tasks": ("shepherd_dialect.workspace_control.queries", "list_tasks"),
    "outputs_for_exact_run": ("shepherd_dialect.workspace_control.queries", "outputs_for_exact_run"),
    "outputs_for_run": ("shepherd_dialect.workspace_control.queries", "outputs_for_run"),
    "read_run_ledger_payload": ("shepherd_dialect.workspace_control.queries", "read_run_ledger_payload"),
    "read_task_ledger_payload": ("shepherd_dialect.workspace_control.queries", "read_task_ledger_payload"),
    "resolve_run_selector": ("shepherd_dialect.workspace_control.queries", "resolve_run_selector"),
    "resolve_task": ("shepherd_dialect.workspace_control.queries", "resolve_task"),
    "run_can_produce_source_identity": (
        "shepherd_dialect.workspace_control.schemas",
        "run_can_produce_source_identity",
    ),
    "run_has_published_workspace_output": (
        "shepherd_dialect.workspace_control.schemas",
        "run_has_published_workspace_output",
    ),
    "run_output_citations": ("shepherd_dialect.workspace_control.queries", "run_output_citations"),
    "run_output_citations_for_exact_run": (
        "shepherd_dialect.workspace_control.queries",
        "run_output_citations_for_exact_run",
    ),
    "run_output_publication_from_seal_handoff": (
        "shepherd_dialect.workspace_control.outputs",
        "run_output_publication_from_seal_handoff",
    ),
    "run_published_workspace_output": ("shepherd_dialect.workspace_control.schemas", "run_published_workspace_output"),
    "run_trace_terminal_status": ("shepherd_dialect.workspace_control.schemas", "run_trace_terminal_status"),
    "run_vcscore_projection": ("shepherd_dialect.workspace_control.queries", "run_vcscore_projection"),
    "run_workspace_output_world_oid": ("shepherd_dialect.workspace_control.schemas", "run_workspace_output_world_oid"),
    "show_run": ("shepherd_dialect.workspace_control.queries", "show_run"),
    "trace_run": ("shepherd_dialect.workspace_control.queries", "trace_run"),
}

__all__ = [
    "FLOW_RUN_SCHEMA",
    "FLOW_SCHEMA",
    "FLOW_TRACE_SCHEMA",
    "FROM_CHECKOUT",
    "RUN_ARGS_SCHEMA",
    "RUN_ARTIFACT_INPUT_SCHEMA",
    "RUN_LEDGER_BINDING",
    "RUN_LEDGER_SCHEMA",
    "TASK_ARTIFACT_BINDING",
    "TASK_ARTIFACT_SCHEMA",
    "TASK_LEDGER_BINDING",
    "TASK_LEDGER_SCHEMA",
    "TASK_REF_SCHEMA",
    "WORKSPACE_REF_SCHEMA",
    "AgentSpec",
    "Changeset",
    "ChangesetStat",
    "DeclaredTaskDependency",
    "DescriptorResolver",
    "Flow",
    "FlowControlClient",
    "GitRepoGrant",
    "LedgerWriteAuthority",
    "May",
    "PendingEffectRef",
    "ReadOnly",
    "ReadWrite",
    "ResolvedTask",
    "ResolvedTaskGraph",
    "RetainedWorkspaceOutputPublicationError",
    "RunArtifactInputRef",
    "RunAuthority",
    "RunAuthorityContext",
    "RunExecutionEvidence",
    "RunLaunchContext",
    "RunOperationRefs",
    "RunOutput",
    "RunOutputArtifact",
    "RunOutputCitationRef",
    "RunOutputPublicationDraft",
    "RunOutputResolutionError",
    "RunOutputResolver",
    "RunOutputSettlementEvidence",
    "RunOutputSettlementPolicy",
    "RunRecord",
    "RunRef",
    "RunRetainedCustody",
    "RunStartError",
    "RunSummary",
    "RunTerminalization",
    "ShepherdRunLedgerDriver",
    "ShepherdTaskArtifactDriver",
    "ShepherdTaskLedgerDriver",
    "ShepherdWorkspace",
    "TaskArtifactLock",
    "TaskArtifactRef",
    "TaskDefinitionVersion",
    "TaskDependencyLock",
    "TaskExecutionRecord",
    "TaskNotFoundError",
    "TaskRef",
    "TaskRegistrationError",
    "TaskRepo",
    "TaskResolutionRecord",
    "TaskSummary",
    "TraceDescriptorNotResolvedError",
    "TraceNotMaterializedError",
    "TraceRef",
    "WorkspaceControlError",
    "WorkspaceRef",
    "WorkspaceRun",
    "WorkspaceTask",
    "agent",
    "get_run",
    "get_run_args",
    "get_task",
    "list_runs",
    "list_tasks",
    "outputs_for_exact_run",
    "outputs_for_run",
    "read_run_ledger_payload",
    "read_task_ledger_payload",
    "resolve_run_selector",
    "resolve_task",
    "run_can_produce_source_identity",
    "run_has_published_workspace_output",
    "run_output_citations",
    "run_output_citations_for_exact_run",
    "run_output_publication_from_seal_handoff",
    "run_published_workspace_output",
    "run_trace_terminal_status",
    "run_vcscore_projection",
    "run_workspace_output_world_oid",
    "show_run",
    "trace_run",
]


def __getattr__(name: str) -> Any:
    try:
        module_name, attr_name = _EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
