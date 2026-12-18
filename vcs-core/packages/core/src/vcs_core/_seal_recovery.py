"""Resolve a single interrupted isolated seal from its completed execution chain."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError, OrphanedOperationsError
from vcs_core._lifecycle_run import read_lifecycle_run
from vcs_core._operation_projection import project_pointer_history
from vcs_core._projection_store import scope_registry_is_fresh, scope_status_is_runtime_open, scope_status_owns_ref
from vcs_core._runtime_types import SealEvidence
from vcs_core._seal_handoff import read_seal_handoff, seal_handoff_ref
from vcs_core._workspace_authority import pending_workspace_authority_records
from vcs_core._workspace_authority_inventory import probe_workspace_authority_pending
from vcs_core._world_authority_finalizer import MAX_AUTHORITY_RETRY_ATTEMPTS, WorldAuthorityFinalizer
from vcs_core.git_store import read_effect_json

if TYPE_CHECKING:
    from vcs_core._operation_projection import ProjectedOperation
    from vcs_core._projection_store import ScopeRegistryEntry
    from vcs_core.types import RetainedOutputQueryResult, ScopeInfo
    from vcs_core.vcscore import VcsCore


def seal_metadata(origin: tuple[str, str] | None, scope: ScopeInfo, parent: ScopeInfo) -> dict[str, object] | None:
    """Record the owning request and completed execution at the durable operation boundary."""
    if origin is None:
        return None
    return {
        "seal_owner": origin[0],
        "execution_id": origin[1],
        "seal_parent": parent.ref,
        "seal_creation": scope.creation_oid,
    }


@dataclass(frozen=True)
class InterruptedSeal:
    """Verified identity of a completed execution, before custody or after explicit cancellation."""

    scope_ref: str
    scope_instance_id: str
    world_id: str
    runtime_operation: str
    snapshot_operation: str | None
    workspace_operation: str | None
    scalar_head: str
    discarded: bool


@dataclass(frozen=True)
class RetainedSeal:
    """One verified, unconsumed output and the execution evidence that preceded its seal."""

    retained: RetainedOutputQueryResult
    runtime_operation: str
    world_id: str
    evidence: dict[str, object]


@dataclass(frozen=True)
class _SealExecution:
    chain: InterruptedSeal
    runtime: ProjectedOperation


def _require(condition: bool, problem: str) -> None:
    if not condition:
        raise InvalidRepositoryStateError(f"Cannot resolve interrupted seal: {problem}")


def _match(owner: VcsCore, entry: ScopeRegistryEntry, key: str) -> _SealExecution | None:
    if not scope_status_is_runtime_open(entry.status) and entry.status not in {"discarded", "retained"}:
        return None
    archived = entry.status == "discarded"
    ref = entry.ref
    if archived or not owner.store.ref_exists(ref):
        ref = f"refs/vcscore/archive/{entry.name}-{entry.instance_id}"
    if not owner.store.ref_exists(ref):
        return None
    tip = owner.store.resolve_to_commit(ref)
    if (
        tip is None
        or read_effect_json(owner.store._repo, tip).get("mg", {}).get("operation", {}).get("phase") != "completed"
    ):
        return None
    last = project_pointer_history(owner.store._repo, tip)
    snapshot = last if last.kind == "filesystem.seal_snapshot" else None
    runtime = last
    if snapshot is not None:
        start = snapshot.commits[-1]
        if start.metadata.get("seal_owner") != key:
            return None
        _require(len(start.parent_oids) == 1, "ambiguous execution")
        previous = owner.store.resolve_to_commit(start.parent_oids[0])
        if previous is None:
            raise InvalidRepositoryStateError("Missing runtime execution commit")
        runtime = project_pointer_history(owner.store._repo, previous)
        _require(
            runtime.operation_id == start.metadata.get("execution_id")
            and entry.parent_ref == start.metadata.get("seal_parent")
            and entry.creation_oid == start.metadata.get("seal_creation"),
            "snapshot origin changed",
        )
    execution = runtime.commits[-1]
    request = execution.metadata.get("seal_request")
    if isinstance(request, dict) and "checkout" in request:
        from vcs_core._workspace_checkout import CheckoutRequirement

        request = dict(request)
        CheckoutRequirement.parse(request.pop("checkout"))
    if snapshot is None and (not isinstance(request, dict) or request.get("owner") != key):
        return None
    _require(
        request == {"owner": key, "parent": owner.ground.ref, "creation": entry.creation_oid}
        and entry.parent_ref == owner.ground.ref
        and entry.isolation_mode == "isolated"
        and execution.metadata.get("reversible_run") is True
        and tuple(execution.parent_oids) == (entry.creation_oid,),
        "execution owner, parent or isolated fork changed",
    )
    world = {"ref": entry.ref, "instance_id": entry.instance_id, "id": entry.world_id}
    for operation in (runtime, snapshot) if snapshot else (runtime,):
        _require(
            operation.phase == "completed"
            and operation.result == "ok"
            and all(
                isinstance(mg := c.metadata.get("mg"), dict) and mg.get("world") == world for c in operation.commits
            ),
            "scope or operation changed",
        )
    chain = InterruptedSeal(
        entry.ref,
        entry.instance_id,
        entry.world_id,
        runtime.operation_id,
        snapshot.operation_id if snapshot else None,
        f"wv_overlay_merge_{snapshot.operation_id}_{snapshot.anchor_oid[:12]}" if snapshot else None,
        last.anchor_oid,
        archived,
    )
    return _SealExecution(chain, runtime)


def _verify_world(owner: VcsCore, seal: InterruptedSeal, origin: str, *, published: bool) -> str:
    manager = owner._world_storage()
    current = WorldAuthorityFinalizer(manager)
    world_oid = current.current_world_oid(seal.scope_ref)
    if world_oid is None:
        raise InvalidRepositoryStateError("Missing interrupted child world")
    world = manager.read_world(world_oid)
    expected = seal.workspace_operation
    if published or world_oid != origin:
        _require(
            expected is not None
            and world.transition.get("input_world") == origin
            and world.transition.get("semantic_op") == "workspace-overlay-merge-selection"
            and world.transition.get("operation_id")
            in {
                expected,
                *(current.retry_operation_id(expected, n) for n in range(1, MAX_AUTHORITY_RETRY_ATTEMPTS + 1)),
            },
            "published world changed",
        )
    return world_oid


def _require_maintenance(owner: VcsCore) -> None:
    """Verify both the live control session and its unreplaced host claim."""
    import os
    from pathlib import Path

    from vcs_core._host_locks import LockRank, holds_lock
    from vcs_core._posix_primitives import read_owned_file

    installation = owner.store._installation
    _require(
        owner._access.maintenance and (installation is None or holds_lock(LockRank.INSTALLATION, installation.root)),
        "exclusive maintenance required",
    )
    lock = read_owned_file(Path(owner._repo_path) / "session.lock", maximum=8192)
    _require(
        lock.decode().splitlines()[:2] == [owner._session_id, str(os.getpid())],
        "exclusive maintenance ownership changed",
    )


def _check_control_session(owner: VcsCore, *, mutate: bool = False) -> None:
    """Check liveness on inert inspection and derive recovery facts normally loaded during activation."""
    from pathlib import Path

    from vcs_core._lock import _holder_is_gone, _read_lock
    from vcs_core._recovery_inventory import orphaned_scope_refs_from_store
    from vcs_core._sibling_group_blockers import refresh_sibling_group_blockers

    if not owner._access.control:
        return
    if mutate or owner._access.maintenance:
        _require_maintenance(owner)
    else:
        lock = Path(owner._repo_path) / "session.lock"
        try:
            lock.lstat()
        except FileNotFoundError:
            pass
        else:
            _require(_holder_is_gone(_read_lock(str(lock))), "the original session is alive or unverified")
    owner._scope_registry_mismatches = list(owner.store.scope_registry_projection_mismatches())
    owner._orphaned_refs = orphaned_scope_refs_from_store(
        owner.store, owner._repo_path, mismatches=tuple(owner._scope_registry_mismatches)
    )
    refresh_sibling_group_blockers(owner)


def resolve_seal_handoff(owner: VcsCore, *, key: str, resume: bool = False) -> InterruptedSeal | None:
    """Classify one persisted isolated seal. Only explicit maintenance may finish this exact handoff."""
    from dataclasses import replace

    from vcs_core._projection_store import scope_registry_frontier

    with owner._lock:
        _require(bool(key) and owner._ground is not None, "open session and exact identity required")
        run = read_lifecycle_run(owner._repo_path)
        if run is None:
            return None
        _check_control_session(owner, mutate=resume)
        _require(
            run.operation == "seal" and run.phase in {"seal_handoff", "seal_runtime_close", "seal_registry"},
            f"requires separate lifecycle recovery for {run.operation} of {run.scope.name!r} ({run.phase})",
        )
        registry = owner.store.require_scope_registry_projection()
        matches = [(row, match) for row in registry.entries if (match := _match(owner, row, key)) is not None]
        _require(len(matches) == 1, "pending handoff requires its exact original execution")
        entry, match = matches[0]
        scope = owner.store.scope_info_from_registry_entry(entry)
        _require(
            run.session_id != owner._session_id
            and run.scope == replace(owner._scope_state(scope), isolated=True)
            and run.parent == replace(owner._scope_state(owner.ground), instance_id=f"ground-{run.session_id}")
            and not run.active_ancestors
            and not run.prepared_effect_counts
            and not run.prepared_substrates
            and all(
                isinstance(mg := c.metadata.get("mg"), dict) and mg.get("session_id") == run.session_id
                for c in match.runtime.commits
            ),
            "lifecycle and isolated execution disagree",
        )
        # The fork is in the registry, while the execution and snapshot are
        # already at this child's tip. No sibling may have advanced with it.
        frontier = tuple(
            replace(row, tip_oid=match.chain.scalar_head) if row.ref == entry.ref else row
            for row in registry.source_refs
        )
        _require(
            (
                entry.status == "retained"
                or (entry.status == "live" and run.scope_registry_head_oid == registry.head_oid)
            )
            and frontier == scope_registry_frontier(owner.store._repo)
            and not owner.store.scope_registry_projection_mismatches()
            and not owner.store.list_open_operations()
            and not probe_workspace_authority_pending(owner._repo_path)
            and not owner._sibling_group_blockers
            and not set(owner._orphaned_refs) - {entry.ref}
            and not any(e.parent_ref == entry.ref and scope_status_owns_ref(e.status) for e in registry.entries),
            "scope changed or another operation must be resolved before finishing the seal",
        )
        origin = owner._world_storage().fork_origin_world_oid(entry.ref, expected_forked_from_ref=owner.ground.ref)
        _verify_world(owner, match.chain, origin, published=match.chain.snapshot_operation is not None)
        existing = read_seal_handoff(owner.store, scope)
        expected = owner._seal.prepare_seal_handoff(scope=scope, parent=owner.ground, output_binding="workspace")
        _require(
            existing is not None
            and existing.handoff == expected.handoff
            and existing.candidate_tuple == expected.candidate_tuple,
            "pending handoff disagrees with the original workspace candidate",
        )
        if resume:
            from vcs_core._vcscore_lifecycle import recover_lifecycle

            _require_maintenance(owner)
            _require(owner._lifecycle_run is None and read_lifecycle_run(owner._repo_path) == run, "lifecycle changed")
            _require(recover_lifecycle(owner) == scope.name, "original seal remains incomplete")
        return match.chain


def resolve_retained_seal(owner: VcsCore, *, key: str) -> RetainedSeal | None:
    """Return an exact completed execution in a fresh session without settling its output.

    An unsealed or archived child is left to the cancellation protocol, including
    its expected registry and pending-publication gaps. A retained match must have
    intact execution, custody and completion evidence or the query fails closed.
    """
    from vcs_core._query_readiness import ReadinessRequest
    from vcs_core._retained_output_queries import _query_retained_entry

    with owner._lock:
        _require(bool(key) and owner._ground is not None, "active session and exact identity required")
        registry = owner.store.require_scope_registry_projection()
        matches = [(e, match) for e in registry.entries if (match := _match(owner, e, key)) is not None]
        _require(len(matches) <= 1, "ambiguous seal owner")
        if not matches or matches[0][0].status != "retained":
            return None
        _check_control_session(owner)
        entry, match = matches[0]
        start = match.runtime.commits[-1].metadata.get("mg")
        session = start.get("session_id") if isinstance(start, dict) else None
        _require(
            isinstance(session, str)
            and bool(session)
            and session != owner._session_id
            and all(
                isinstance(mg := c.metadata.get("mg"), dict) and mg.get("session_id") == session
                for c in match.runtime.commits
            ),
            "the executing session has not ended",
        )
        _require(
            owner._lifecycle_run is None
            and read_lifecycle_run(owner._repo_path) is None
            and not owner._orphaned_operations
            and not owner._orphaned_refs
            and not owner._sibling_group_blockers
            and not owner._scope_registry_mismatches
            and not owner.store.list_open_operations()
            and scope_registry_is_fresh(owner.store._repo, registry)
            and not owner.store.scope_registry_projection_mismatches()
            and not any(e.parent_ref == entry.ref and scope_status_owns_ref(e.status) for e in registry.entries)
            and owner.query_readiness(ReadinessRequest.create(command="vcscore.runtime")).allowed,
            "an unresolved operation, registry change or dependent prevents retained recovery",
        )
        retained = _query_retained_entry(owner, registry, entry, binding="workspace")
        if retained is None or retained.state != "unconsumed":
            raise InvalidRepositoryStateError("Expected one valid unconsumed workspace output.")
        origin = owner._world_storage().fork_origin_world_oid(entry.ref, expected_forked_from_ref=owner.ground.ref)
        # A no-op seal borrows the selected tree. Any snapshot must instead own its exact publication.
        output = _verify_world(owner, match.chain, origin, published=match.chain.snapshot_operation is not None)
        _require(
            retained.parent_basis_world_oid == origin and retained.output_world_oid == output,
            "retained basis or output changed",
        )
        try:
            evidence = SealEvidence.capture(match.runtime.commits[0].metadata.get("seal_evidence"))
        except (TypeError, ValueError) as exc:
            raise InvalidRepositoryStateError("Missing or invalid execution completion evidence.") from exc
        return RetainedSeal(retained, match.runtime.operation_id, entry.world_id, evidence.payload)


def resolve_interrupted_seal(owner: VcsCore, *, key: str, cancel: bool = False) -> InterruptedSeal:
    """Inspect or cancel one proven abandoned execution. Mutation requires exclusive ownership.

    The scalar archive retains the same owner proof if ledger publication must be retried.
    No retained output, shared child or unrelated publication can enter this path.
    """
    with owner._lock:
        _require(bool(key) and owner._ground is not None, "active session and exact identity required")
        _check_control_session(owner, mutate=cancel)
        if owner._orphaned_operations:
            raise OrphanedOperationsError(
                attempted="resolve interrupted seal", operations=[op.ref for op in owner._orphaned_operations]
            )
        _require(not owner.store.list_open_operations(), "an operation is still open")
        _require(
            owner._lifecycle_run is None and read_lifecycle_run(owner._repo_path) is None,
            "lifecycle recovery is pending",
        )
        registry = owner.store.require_scope_registry_projection()
        matches = [found for row in registry.entries if (found := _match(owner, row, key)) is not None]
        _require(
            len(matches) == 1 and registry.entries_by_ref[matches[0].chain.scope_ref].status != "retained",
            "expected exactly one interrupted seal for this owner",
        )
        seal = matches[0].chain
        ref = seal.scope_ref
        manager = owner._world_storage()
        current = WorldAuthorityFinalizer(manager)
        archived = not owner.store.ref_exists(ref)
        # Registry-wide queries reject even the expected archive/registry gap.
        # The exact handoff is authoritative even before status becomes retained.
        entry = registry.entries_by_ref[ref]
        _require(
            not owner.store.ref_exists(seal_handoff_ref(entry.name, entry.instance_id)),
            "child has retained custody",
        )
        if seal.discarded:
            _require(archived, "discarded child still has a live ref")
            if current.current_world_oid(ref) is None:
                return seal
        # The scalar archive, registry and world ref are distinct writes.
        # Allow only this exact interrupted transition to complete.
        _require(
            (ref in owner._orphaned_refs or archived)
            and all(
                archived and m.ref == ref and m.kind == "registry_live_ref_missing"
                for m in owner._scope_registry_mismatches
            )
            and not owner._sibling_group_blockers
            and not any(e.parent_ref == ref and scope_status_owns_ref(e.status) for e in registry.entries),
            "child is live, protected or has unresolved dependents",
        )
        # An invalid pending record must never look like an unpublished fork.
        inventory = probe_workspace_authority_pending(owner._repo_path)
        pending = pending_workspace_authority_records(owner._repo_path)
        _require(len(inventory) == len(pending), "invalid workspace publication")
        origin = manager.fork_origin_world_oid(ref, expected_forked_from_ref=owner.ground.ref)
        if pending:
            _require(not archived, "archived child has pending publication")
            _require(seal.snapshot_operation is not None, "publication without a snapshot")
            _require(len(pending) == 1, "unrelated pending publications")
            item = pending[0]
            _require(item.expected_input_world_oid == origin, "workspace publication basis changed")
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
        # Pin reconciliation runs at activation. Before protection there is
        # no workspace operation to finish. Require the exact unchanged fork,
        # never merely an absent transition or the parent's current world.
        _verify_world(owner, seal, origin, published=bool(pending))
        if cancel:
            if archived:
                from vcs_core._vcscore_lifecycle import _publish_scope_registry_status_locked

                scope = owner.store.scope_info_from_registry_entry(entry)
                _publish_scope_registry_status_locked(owner, scope=scope, status="discarded")
                owner._discard_v2_scope_world(scope)
                owner._orphaned_refs = [item for item in owner._orphaned_refs if item != ref]
            else:
                completed = owner.archive_orphaned_scopes(exclude_refs=set(owner._orphaned_refs) - {ref})
                _require(completed == [entry.name], "exact child archive failed")
            return resolve_interrupted_seal(owner, key=key)
        return seal


def fork_checkpoint(owner: VcsCore, *, key: str) -> str:
    """Bind a pre-execution request to its session and the versioned scope registry.

    Every successful fork publishes a new registry revision. Discard or archive
    also advances it. Unchanged live scope names alone are insufficient proof.
    """
    with owner._lock:
        _require(bool(key) and owner._ground is not None, "an active session and an owner are required")
        revision = owner.store.require_scope_registry_projection().head_oid
        return f"{owner._session_id}:{revision}:{key}"


def verify_unstarted_fork(owner: VcsCore, *, key: str, checkpoint: str) -> bool:
    """Prove the owning session ended before creating any child. Require exclusive activation."""
    from vcs_core._projection_store import first_registry_fork_session

    with owner._lock:
        _require(owner._ground is not None and bool(key), "an active session and an owner are required")
        session, revision, recorded_key = checkpoint.split(":", 2)
        if recorded_key != key:
            return False
        registry = owner.store.require_scope_registry_projection()
        if registry.head_oid != revision:
            # A later independent activation may have created and discarded
            # another child. Only its first versioned transition can establish
            # that the original session had already ended without a fork.
            following = first_registry_fork_session(owner.store._repo, after=revision, head=registry.head_oid)
            if not following or following == session:
                return False
        _check_control_session(owner)
        _require(bool(session) and session != owner._session_id, "the staging session has not ended")
        _require(
            owner._lifecycle_run is None
            and read_lifecycle_run(owner._repo_path) is None
            and not owner._orphaned_operations
            and not owner._orphaned_refs
            and not owner._sibling_group_blockers
            and not owner._scope_registry_mismatches
            and not owner.store.list_open_operations()
            and scope_registry_is_fresh(owner.store._repo, registry)
            and not owner.store.scope_registry_projection_mismatches()
            and not probe_workspace_authority_pending(owner._repo_path),
            "unresolved operation or scope prevents cancellation before execution",
        )
        return True
