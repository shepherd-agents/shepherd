"""Workspace publication admission, recovery inventory and identity checks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core import _workspace_authority_pins as workspace_pins
from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._identity import read_ground_world_id
from vcs_core._projection_store import scope_status_is_runtime_open
from vcs_core._workspace_authority import (
    WorkspaceAuthorityPending,
    clear_pending_workspace_authority,
    pending_workspace_authority_records,
    pending_workspace_authority_records_for_scope,
)
from vcs_core._world_storage_installation import DEFAULT_WORKSPACE_STORE_ID
from vcs_core.store import GROUND_REF

if TYPE_CHECKING:
    from vcs_core.types import ScopeInfo
    from vcs_core.vcscore import VcsCore


def reconcile(owner: VcsCore) -> None:
    from vcs_core._world_storage_installation import default_world_storage_exists

    if not default_world_storage_exists(owner._repo_path):
        return
    manager = owner._world_storage()
    with workspace_pins.workspace_writer(manager, owner._repo_path):
        workspace_pins.reconcile(manager.store(DEFAULT_WORKSPACE_STORE_ID).repo, owner._repo_path)
        # A stop during explicit orphan archival may leave just the pin.
        # Cleanup requires the exact terminal registry receipt and both
        # scope refs absent. A live protected child is never discarded.
        for record in pending_workspace_authority_records(owner._repo_path):
            if record.scope_ref == GROUND_REF or record.scope_ref in owner.store._repo.references:
                continue
            if record.scope_ref in manager.world_store.repo.references:
                continue
            entry = owner.store.require_scope_registry_projection().entries_by_ref.get(record.scope_ref)
            if entry is not None and entry.status == "discarded":
                owner._retire_discarded_workspace_authority(owner.store.scope_info_from_registry_entry(entry))


def retire(owner: VcsCore, scope: ScopeInfo) -> None:
    for pending in pending_workspace_authority_records_for_scope(owner._repo_path, scope.ref):
        if (pending.scope_name, pending.scope_instance_id, pending.scope_world_id) != (
            scope.name,
            scope.instance_id,
            scope.world_id,
        ):
            raise InvalidRepositoryStateError("Discarded scope and pending workspace identity disagree.")
        if pending.workspace_tree_oid is None:
            clear_pending_workspace_authority(owner._repo_path, pending.operation_id)
            continue
        manager = owner._world_storage()
        with workspace_pins.workspace_writer(manager, owner._repo_path):
            owner._release_workspace_authority(pending)


def require_source(owner: VcsCore, pending: WorkspaceAuthorityPending, *, published: bool = False) -> None:
    if pending.scope_ref == GROUND_REF:
        # Ground instances are session-local. The immutable pin binds the original
        # session instance, and the installation identity survives a restart.
        if pending.scope_name != "ground" or pending.scope_world_id != read_ground_world_id(owner._repo_path):
            raise InvalidRepositoryStateError("Ground workspace identity changed.")
    else:
        entry = owner.store.require_scope_registry_projection().entries_by_ref.get(pending.scope_ref)
        if (
            entry is None
            or not scope_status_is_runtime_open(entry.status)
            or (entry.name, entry.instance_id, entry.world_id)
            != (pending.scope_name, pending.scope_instance_id, pending.scope_world_id)
        ):
            raise InvalidRepositoryStateError("Workspace scope instance changed.")
    source = owner.store.resolve_to_commit(pending.scope_ref)
    if source is None or str(source.id) != pending.scalar_source_commit:
        raise InvalidRepositoryStateError("Workspace scalar source commit changed.")
    manager = owner._world_storage()
    if not published and owner._current_v2_world_oid(manager, pending.scope_ref) != pending.expected_input_world_oid:
        raise InvalidRepositoryStateError("Workspace input world changed.")
    if pending.expected_input_world_oid is not None:
        world = manager.read_world(pending.expected_input_world_oid)
        original = world.snapshot.by_binding().get(pending.workspace_output_binding)
        if original is not None:
            workspace_pins.resolve_workspace_head(manager, pending.expected_input_world_oid, original)


def recover(owner: VcsCore, mode: str = "resume") -> tuple[str, ...]:
    if mode != "resume":
        raise ValueError(f"Unknown workspace authority recovery mode: {mode!r}")
    from vcs_core._readiness_admission import (
        require_recovery_targets_allowed,
        workspace_authority_operation_journal_recovery_targets,
        workspace_authority_recovery_targets,
        workspace_authority_related_recovery_targets,
    )
    from vcs_core._workspace_authority_inventory import probe_workspace_authority_pending

    recovered: list[str] = []
    with owner._lock:
        owner._reconcile_workspace_authority_pins()
        require_recovery_targets_allowed(
            owner,
            attempted="recover workspace authority",
            targets=(
                *workspace_authority_recovery_targets(owner),
                *workspace_authority_related_recovery_targets(owner),
                *workspace_authority_operation_journal_recovery_targets(owner),
            ),
        )
        for item in probe_workspace_authority_pending(owner._repo_path):
            if item.health.validity != "valid":
                issue_codes = ", ".join(item.health.issue_codes) or item.health.primary_issue
                raise InvalidRepositoryStateError(
                    f"workspace authority inventory item {item.id!r} is invalid: {issue_codes}"
                )
        for pending in pending_workspace_authority_records(owner._repo_path):
            owner._recover_workspace_authority_pending(pending)
            recovered.append(pending.operation_id)
    return tuple(recovered)
