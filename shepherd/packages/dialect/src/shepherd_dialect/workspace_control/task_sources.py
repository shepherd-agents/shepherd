"""Task identity and GitRepo grant-binding helpers used by the workspace facade.

The historical filename remains because execution and Lane C import these helpers. Source capture,
callable compilation, generated ``__main__`` modules, and registration metadata are owned by the
prepared registration path and deliberately do not live here.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from shepherd_dialect.workspace_control._confined_task_executor import ConfinedBindingAuthority
from shepherd_dialect.workspace_control.errors import RunStartError, WorkspaceControlError
from shepherd_dialect.workspace_control.prepared_contracts import PreparedTaskContract

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shepherd_dialect.workspace_control.task_contracts import CompiledTaskContract


def _default_task_id(import_path: str) -> str:
    return import_path.replace(":", ".")


def _workspace_gitrepo_grants_by_param_contract(
    contract: CompiledTaskContract | PreparedTaskContract,
) -> dict[str, Any]:
    """Rehydrate every captured GitRepo grant from the typed contract."""
    from shepherd_dialect.workspace_control.authority import GitRepoGrantDescriptor

    if isinstance(contract, PreparedTaskContract):
        parameters = contract.to_json()["parameters"]
        assert isinstance(parameters, list)
        grants = {}
        for parameter in parameters:
            if (
                not isinstance(parameter, dict)
                or "grant" not in parameter
                or not isinstance(parameter.get("name"), str)
            ):
                continue
            grant = GitRepoGrantDescriptor.from_descriptor(parameter["grant"])
            # The prepared contract's `mutates=True` means a writable handle. The settlement
            # Match grammar uses `mutates=True` as an exact request predicate, which would
            # exclude an exact empty tree diff. In that grammar, writable is unconstrained;
            # `mutates=False` remains the read-only restriction.
            grants[parameter["name"]] = GitRepoGrantDescriptor(
                grant_ref=grant.grant_ref,
                clauses=tuple(
                    replace(clause, mutates=None) if clause.mutates is True else clause for clause in grant.clauses
                ),
            )
        return grants
    return {
        parameter.name: GitRepoGrantDescriptor.from_descriptor(parameter.grant)
        for parameter in contract.parameters
        if parameter.grant is not None
    }


def _workspace_gitrepo_grant_from_contract(contract: CompiledTaskContract | PreparedTaskContract) -> Any | None:
    grants = list(_workspace_gitrepo_grants_by_param_contract(contract).values())
    if not grants:
        return None
    if len(grants) != 1:
        raise RunStartError("workspace-control GitRepo grant v0 supports exactly one repo grant")
    return grants[0]


def _single_gitrepo_grant_param_contract(contract: CompiledTaskContract | PreparedTaskContract) -> str:
    grants = _workspace_gitrepo_grants_by_param_contract(contract)
    if not grants:
        raise RunStartError(
            "workspace run requires a GitRepo handle parameter; annotate the workspace handle as "
            "GitRepo or May[GitRepo, ...]"
        )
    if len(grants) != 1:
        raise RunStartError(
            "run(repo=...) requires exactly one GitRepo handle parameter; use bindings={...} for multi-handle tasks"
        )
    return next(iter(grants))


def _single_binding_handle_authority_contract(
    *,
    contract: CompiledTaskContract | PreparedTaskContract,
    authority: str,
) -> ConfinedBindingAuthority:
    return ConfinedBindingAuthority(
        param=_single_gitrepo_grant_param_contract(contract),
        binding="workspace",
        authority=authority,
        root="",
    )


def _linked_call_handle_bindings_contract(
    contract: CompiledTaskContract | PreparedTaskContract,
    *,
    repo: Any,
    kwargs: Mapping[str, Any],
) -> dict[str, Any]:
    grants = _workspace_gitrepo_grants_by_param_contract(contract)
    if not grants:
        return {}
    if len(grants) != 1:
        raise RunStartError("linked task calls currently require zero or one GitRepo handle parameter")
    if repo is None:
        raise RunStartError("linked task call requires an inherited GitRepo handle")
    (param,) = grants
    if param in kwargs:
        raise WorkspaceControlError(f"binding parameter {param!r} collides with task arguments — refusing to inject")
    return {param: repo}


def _join_bindings_to_grants(
    *,
    binding_roots: Mapping[str, str],
    grants_by_param: Mapping[str, Any],
) -> list[tuple[str, str, Any]]:
    """Join named bindings to grants and fail closed on any orphan (Lane C, LC-3b)."""
    binding_names = set(binding_roots)
    granted_params = set(grants_by_param)
    missing_binding = sorted(granted_params - binding_names)
    if missing_binding:
        raise WorkspaceControlError(
            "these granted parameters have no matching binding (would run ungranted): "
            f"{missing_binding}; pass each as bindings={{'<name>': handle}}"
        )
    ungranted_binding = sorted(binding_names - granted_params)
    if ungranted_binding:
        raise WorkspaceControlError(
            "these bindings have no matching May[GitRepo, ...] parameter (silent authority): "
            f"{ungranted_binding}; declare each parameter's grant in the task signature"
        )
    return [(name, binding_roots[name], grants_by_param[name]) for name in sorted(binding_names)]
