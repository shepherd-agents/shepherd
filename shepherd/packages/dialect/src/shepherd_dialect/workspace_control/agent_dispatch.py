"""Bind an admitted declaration before a provider can observe it or open credentials."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from shepherd_dialect.workspace_control._prepared_json import MAX_BYTES, MAX_COLLECTION
from shepherd_dialect.workspace_control.agent_spec import writer_spec
from shepherd_dialect.workspace_control.errors import RunStartError, WorkspaceControlError
from shepherd_dialect.workspace_control.input_refs import RunArtifactInputRef, iter_run_artifact_input_refs
from shepherd_dialect.workspace_control.runtime_provider import (
    CLAUDE_WORKSPACE_INPUT_DIR,
    ClaudeWorkspaceRuntimeProvider,
    StaticWorkspaceRuntimeProvider,
    WorkspaceProviderTaskIdentity,
    WorkspaceRuntimeInputArtifact,
)
from shepherd_dialect.workspace_control.task_sources import _single_gitrepo_grant_param_contract
from shepherd_dialect.workspace_control.task_values import MAX_VALUE_DEPTH

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shepherd_runtime.nucleus import GitRepo
    from vcs_core.runtime_api import VcsCore

    from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskLock, PreparedTaskVersion
    from shepherd_dialect.workspace_control.runtime_provider import WorkspaceRunRuntimePlan
    from shepherd_dialect.workspace_control.text_edits import TextEdit
    from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace


def _references(value: object, budget: list[int], depth: int = 0) -> object:
    """Project only the explicit citation type. The bounded value codec checks ordinary data."""
    budget[0] -= 1
    if depth > MAX_VALUE_DEPTH or budget[0] < 0:
        raise ValueError("agent input exceeds structural limits")
    if (type(value) is dict or type(value) is list or type(value) is tuple) and len(value) > MAX_COLLECTION:
        raise ValueError("agent input exceeds the collection limit")
    if type(value) is RunArtifactInputRef:
        return value.to_json()
    if type(value) is dict:
        return {key: _references(item, budget, depth + 1) for key, item in value.items()}
    if type(value) is list:
        return [_references(item, budget, depth + 1) for item in value]
    if type(value) is tuple:
        return tuple(_references(item, budget, depth + 1) for item in value)
    return value


def check_dispatch(task: PreparedTaskVersion, plan: WorkspaceRunRuntimePlan, *, named: bool) -> None:
    """Check implementation and binding shape before probing the host."""
    if named and plan.uses_execution_provider:
        raise RunStartError("multi-binding runs do not support runtime execution providers")
    if task.kind == "python":
        if plan.uses_execution_provider:
            raise RunStartError("Python tasks cannot take a provider override. Register an agent declaration instead.")
        return
    if task.kind != "agent" or plan.provider_kind is None:
        raise RunStartError("an agent declaration requires an explicit supported runtime provider")
    _single_gitrepo_grant_param_contract(task.contract)
    if plan.provider_kind == "static":
        if task.contract != writer_spec().contract:
            raise RunStartError(
                "static requires the exact text writer contract. Use ws.propose(repo=..., path=..., text=...)."
            )
    elif task.task_id == writer_spec().name:
        raise RunStartError("the built-in proposal writer only accepts the static provider")


def bind_agent(
    mg: VcsCore,
    task: PreparedTaskVersion,
    plan: WorkspaceRunRuntimePlan,
    args: Mapping[str, object],
    *,
    repo: GitRepo | None,
    writable: bool,
) -> tuple[dict[str, object], TextEdit | None]:
    """Bind defaults and handles once, keeping text outside the scalar argument codec."""
    from shepherd_dialect.workspace_control.text_edits import prepare_text

    handle = _single_gitrepo_grant_param_contract(task.contract)
    editor = None
    values = dict(args)
    try:
        if plan.provider_kind == "static":
            if not writable:
                raise RunStartError("a text proposal requires writable repository authority")
            if not {"output_path", "output_text"} <= values.keys():
                raise RunStartError("the static writer requires output_path and output_text")
            editor = prepare_text(mg, {key: values.pop(key) for key in ("output_path", "output_text")}, repo=repo)
            # Bind the scalar shape with a placeholder. The content itself has a
            # separate byte limit and its descriptor replaces both fields below.
            values.update(output_text="", output_path=editor.path)
        budget = [MAX_BYTES]
        bound = task.contract.bind_call(
            (), {name: _references(value, budget) for name, value in values.items()}, handle_slots={handle: object()}
        )
        result = dict(bound.arguments)
        del result[handle]
        if editor is not None:
            inputs = result["inputs"]
            for value in inputs.values():
                if type(value) is not dict or RunArtifactInputRef.from_json(value).to_json() != value:
                    raise RunStartError("writer inputs must be exact retained artifact references")
            result = dict(editor.descriptor())
            if inputs:
                result["inputs"] = inputs
        return result, editor
    except (TypeError, ValueError, OSError) as exc:
        raise RunStartError(f"cannot bind agent arguments: {exc}") from exc


def agent_provider(
    workspace: ShepherdWorkspace,
    lock: PreparedTaskLock,
    plan: WorkspaceRunRuntimePlan,
    args: Mapping[str, object],
    *,
    authority: str,
    jailed: bool,
    metadata: dict[str, object],
    edit: TextEdit | None,
) -> StaticWorkspaceRuntimeProvider | ClaudeWorkspaceRuntimeProvider:
    """Construct a provider from the same verified lock that was bound at admission."""
    if lock.kind != "agent":
        raise RunStartError("execution providers require an admitted agent")
    identity = WorkspaceProviderTaskIdentity(task_id=lock.task_id, version=lock.version)
    metadata["contract_digest"] = lock.contract.digest
    metadata["launch_confined_attempted"] = False
    metadata["runtime_provider"] = plan.provider_kind
    if plan.model_name is not None:
        metadata["runtime_model"] = plan.model_name
    if plan.provider_kind == "static":
        if edit is None:
            raise RunStartError("missing admitted text proposal")
        metadata["proposal"] = edit.descriptor()
        return StaticWorkspaceRuntimeProvider(
            edit=edit,
            task_identity=identity,
            kwargs=dict(args),
            model_name=plan.model_name,
            enforce_with_launch_confined=jailed,
            launch_metadata=metadata,
        )
    if plan.provider_kind != "claude" or not jailed or edit is not None:
        raise RunStartError("Claude runtime workspace runs require native jail placement")
    metadata["runtime_provider_transport"] = "claude-headless"
    metadata["network_credential_posture"] = "advisory"
    return ClaudeWorkspaceRuntimeProvider(
        task_identity=identity,
        contract=lock.contract,
        authority=authority,
        kwargs=dict(args),
        model_name=plan.model_name,
        input_artifacts=_workspace_runtime_input_artifacts(workspace, args),
        launch_metadata=metadata,
    )


def _workspace_runtime_input_artifacts(
    workspace: ShepherdWorkspace,
    args: Mapping[str, object],
) -> tuple[WorkspaceRuntimeInputArtifact, ...]:
    return tuple(
        _workspace_runtime_input_artifact(workspace, ref, index=index)
        for index, ref in enumerate(iter_run_artifact_input_refs(args), start=1)
    )


def _workspace_runtime_input_artifact(
    workspace: ShepherdWorkspace,
    ref: RunArtifactInputRef,
    *,
    index: int,
) -> WorkspaceRuntimeInputArtifact:
    matches = [
        output
        for output in workspace.runs.outputs(run_ref=ref.run_ref, binding=ref.binding)
        if output.output_id == ref.output_id
    ]
    if not matches:
        raise WorkspaceControlError(f"run artifact input ref cannot resolve output {ref.output_id!r}")
    output = matches[0]
    data = output.read_file(ref.path)
    if data is None:
        raise WorkspaceControlError(f"run artifact input ref path is not present: {ref.path!r}")
    label = _runtime_input_label(ref)
    materialized_path = f"{CLAUDE_WORKSPACE_INPUT_DIR}/{index:02d}-{label}/{PurePosixPath(ref.path).as_posix()}"
    return WorkspaceRuntimeInputArtifact(
        source_run_ref=ref.run_ref,
        source_output_id=ref.output_id,
        source_output_name=ref.output_name,
        source_binding=ref.binding,
        source_path=ref.path,
        materialized_path=materialized_path,
        content=data[0],
        label=ref.label,
        content_digest=ref.content_digest,
    )


def _runtime_input_label(ref: RunArtifactInputRef) -> str:
    raw = ref.label or ref.output_id
    label = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in raw.lower()).strip("-")
    return label[:48] or "artifact"
