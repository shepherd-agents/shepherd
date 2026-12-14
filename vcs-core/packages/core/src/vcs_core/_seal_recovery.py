"""Resolve a single interrupted isolated seal from its committed snapshot chain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._operation_projection import project_pointer_history
from vcs_core._workspace_authority import pending_workspace_authority_records
from vcs_core._world_authority_finalizer import MAX_AUTHORITY_RETRY_ATTEMPTS, WorldAuthorityFinalizer
from vcs_core.git_store import read_effect_json

if TYPE_CHECKING:
    from vcs_core._projection_store import ScopeRegistryEntry
    from vcs_core.vcscore import VcsCore


@dataclass(frozen=True)
class InterruptedSeal:
    """Verified identity of a snapshot, before custody or after explicit cancellation."""

    scope_ref: str
    scope_instance_id: str
    world_id: str
    runtime_operation: str
    snapshot_operation: str
    workspace_operation: str
    scalar_head: str
    discarded: bool


def _require(condition: bool, problem: str) -> None:
    if not condition:
        raise InvalidRepositoryStateError(f"Cannot resolve interrupted seal: {problem}")


def _match(owner: VcsCore, entry: ScopeRegistryEntry, key: str) -> InterruptedSeal | None:
    if entry.status not in {"live", "discarded"}:
        return None
    archived = entry.status == "discarded"
    ref = f"refs/vcscore/archive/{entry.name}-{entry.instance_id}" if archived else entry.ref
    if not owner.store.ref_exists(ref):
        return None
    tip = owner.store.resolve_to_commit(ref)
    if (
        tip is None
        or read_effect_json(owner.store._repo, tip).get("mg", {}).get("operation", {}).get("kind")
        != "filesystem.seal_snapshot"
    ):
        return None
    snapshot = project_pointer_history(owner.store._repo, tip)
    start = snapshot.commits[-1]
    if start.metadata.get("seal_owner") != key:
        return None
    _require(
        entry.parent_ref == owner.ground.ref == start.metadata.get("seal_parent")
        and entry.isolation_mode == "isolated"
        and entry.creation_oid == start.metadata.get("seal_creation"),
        "parent or isolated fork changed",
    )
    _require(len(start.parent_oids) == 1, "ambiguous execution")
    previous = owner.store.resolve_to_commit(start.parent_oids[0])
    if previous is None:
        raise InvalidRepositoryStateError("Missing runtime execution commit")
    runtime = project_pointer_history(owner.store._repo, previous)
    _require(
        runtime.operation_id == start.metadata.get("execution_id")
        and runtime.commits[-1].metadata.get("reversible_run") is True
        and tuple(runtime.commits[-1].parent_oids) == (entry.creation_oid,),
        "runtime operation changed",
    )
    world = {"ref": entry.ref, "instance_id": entry.instance_id, "id": entry.world_id}
    for operation in (runtime, snapshot):
        _require(
            operation.phase == "completed"
            and operation.result == "ok"
            and all(c.metadata["mg"]["world"] == world for c in operation.commits),
            "scope or operation changed",
        )
    return InterruptedSeal(
        entry.ref,
        entry.instance_id,
        entry.world_id,
        runtime.operation_id,
        snapshot.operation_id,
        f"wv_overlay_merge_{snapshot.operation_id}_{snapshot.anchor_oid[:12]}",
        snapshot.anchor_oid,
        archived,
    )


def resolve_interrupted_seal(owner: VcsCore, *, key: str, cancel: bool = False) -> InterruptedSeal:
    """Inspect or cancel one proven abandoned snapshot. Requires exclusive activation.

    The scalar archive retains the same owner proof if ledger publication must be retried.
    No retained output, shared child or unrelated publication can enter this path.
    """
    with owner._lock:
        _require(bool(key) and owner._ground is not None, "active session and exact identity required")
        registry = owner.store.require_scope_registry_projection()
        matches = [found for row in registry.entries if (found := _match(owner, row, key)) is not None]
        _require(len(matches) == 1, "expected exactly one interrupted seal for this owner")
        seal = matches[0]
        ref = seal.scope_ref
        manager = owner._world_storage()
        current = WorldAuthorityFinalizer(manager)
        if seal.discarded:
            _require(
                not owner.store.ref_exists(ref) and current.current_world_oid(ref) is None, "archive is incomplete"
            )
            return seal
        _require(
            ref in owner._orphaned_refs
            and not owner._scope_registry_mismatches
            and not owner._sibling_group_blockers
            and not owner._orphaned_operations
            and not any(e.parent_ref == ref and e.status == "live" for e in registry.entries),
            "child is live, protected or has unresolved dependents",
        )
        _require(
            not any(row.scope_ref == ref for row in owner.list_retained_outputs(binding="workspace")),
            "child has retained custody",
        )
        pending = pending_workspace_authority_records(owner._repo_path)
        if pending:
            _require(len(pending) == 1, "unrelated pending publications")
            item = pending[0]
            _require(
                (
                    item.scope_ref,
                    item.scope_instance_id,
                    item.scope_world_id,
                    item.scalar_source_commit,
                    item.operation_id,
                    item.source_operation_id,
                    item.workspace_output_binding,
                    item.driver_command,
                    item.advance_materialized,
                )
                == (
                    ref,
                    seal.scope_instance_id,
                    seal.world_id,
                    seal.scalar_head,
                    seal.workspace_operation,
                    seal.snapshot_operation,
                    "workspace",
                    "overlay-merge",
                    False,
                ),
                "unrelated publication",
            )
            if not cancel:
                return seal
            owner.recover_workspace_authority()
        world = manager.read_world(ref)
        expected = seal.workspace_operation
        _require(
            world.transition.get("semantic_op") == "workspace-overlay-merge-selection"
            and world.transition.get("operation_id")
            in {
                expected,
                *(current.retry_operation_id(expected, n) for n in range(1, MAX_AUTHORITY_RETRY_ATTEMPTS + 1)),
            },
            "published world changed",
        )
        if cancel:
            archived = owner.archive_orphaned_scopes(exclude_refs=set(owner._orphaned_refs) - {ref})
            _require(archived == [registry.entries_by_ref[ref].name], "exact child archive failed")
            return resolve_interrupted_seal(owner, key=key)
        return seal
