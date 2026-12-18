"""MaterializationController — push/plan/recover materialization for one session.

P3 (V3.3): the former ``owner: VcsCore`` free-function module is now a
collaborator *class*. Unlike ``SealController``/``QueryService`` (true no-owner
extractions), materialization builds a wide ``MaterializationDependencies`` view
over VcsCore's own state, so the controller **holds ``owner``** rather than taking a
``SessionState`` + injected callables — the honest shape for orchestration-adjacent
code (see ``P3-forward-exploration.md``). This retires the free-function pattern and
keeps the fake-owner unit seam; it does not break the ``<-> vcscore`` cycle.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._lock import acquire_session_lock, release_session_lock
from vcs_core._materialization_coordinator import (
    FileMaterializationState,
    GroundScopeAccess,
    MaterializationAdmission,
    MaterializationCoordinator,
    MaterializationDependencies,
    SubstrateMaterializerSource,
)
from vcs_core._readiness_admission import (
    recovery_targets_for_kinds,
    require_readiness_allowed,
    require_recovery_targets_allowed,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from vcs_core._materialization_coordinator import MaterializationRecoveryReport
    from vcs_core._query_readiness import ReadinessOperationAuthority
    from vcs_core.materialization import MaterializationAssessment
    from vcs_core.types import MaterializationPlan, ScopeInfo
    from vcs_core.vcscore import VcsCore


class _VcsCoreGroundScopeAccess(GroundScopeAccess):
    def __init__(self, owner: VcsCore) -> None:
        self._owner = owner

    def get(self) -> ScopeInfo | None:
        return self._owner._ground

    def set(self, scope: ScopeInfo | None) -> None:
        self._owner._ground = scope

    def make(self) -> ScopeInfo:
        return self._owner._make_ground_scope()


class MaterializationController:
    """Materialization operations for one VcsCore session (holds ``owner``)."""

    def __init__(self, owner: VcsCore) -> None:
        self._owner = owner

    def plan_push(self) -> MaterializationPlan:
        with self._owner._lock:
            return MaterializationCoordinator(self._dependencies()).plan_push()

    def assess_push(self) -> MaterializationAssessment:
        with self._owner._lock:
            return MaterializationCoordinator(self._dependencies()).assess_push()

    def inspect_interrupted_push(self) -> MaterializationPlan | None:
        with self._owner._lock:
            return MaterializationCoordinator(self._dependencies()).inspect_interrupted_push()

    def push(self, *, dry_run: bool = False, up_to: str | None = None) -> MaterializationPlan:
        from contextlib import nullcontext

        from vcs_core._project_storage import physical_ownership

        with self._owner._lock, nullcontext() if dry_run else physical_ownership(self._owner._store):
            return MaterializationCoordinator(self._dependencies()).push(dry_run=dry_run, up_to=up_to)

    def reset_to_materialized(self) -> int:
        with self._owner._lock:
            return MaterializationCoordinator(self._dependencies()).reset_to_materialized()

    def recover_materialization(self, mode: str = "repair") -> MaterializationRecoveryReport:
        owner = self._owner
        with owner._lock:
            require_recovery_targets_allowed(
                owner,
                attempted="recover materialization",
                targets=recovery_targets_for_kinds(owner, "dirty_push", "materialization_run"),
            )
            from vcs_core._project_storage import physical_ownership

            with physical_ownership(owner._store), self._recovery_session_lock():
                return MaterializationCoordinator(self._dependencies()).recover_materialization(mode=mode)

    def recover_dirty_push(self, mode: str = "repair") -> None:
        self.recover_materialization(mode=mode)

    def clear_materialization_state(self) -> None:
        with self._owner._lock:
            MaterializationCoordinator(self._dependencies()).clear_materialization_state()

    def _dependencies(self) -> MaterializationDependencies:
        from vcs_core._substrate_runtime import builtin_workspace

        owner = self._owner
        explicit = getattr(owner, "_workspace", None)
        workspace = builtin_workspace(owner._store, Path(explicit) if explicit else None)

        def coordination_cursors() -> tuple[str, str] | None:
            from vcs_core.store import Store

            if not hasattr(owner._store, "_repo"):
                return None
            return (
                str(owner._store._repo.references[Store.MAT_REF].target),
                str(owner._store._repo.references[Store.GROUND_REF].target),
            )

        def advance_coordination_target(target: str, baseline: str) -> None:
            owner._store._advance_materialized_to(target, expected_baseline_oid=baseline)

        def readiness_admission(
            command: str,
            attempted: str,
            authorized_operations: tuple[ReadinessOperationAuthority, ...],
            scope_selector: str | None,
        ) -> None:
            require_readiness_allowed(
                owner,
                command=command,
                attempted=attempted,
                authorized_operations=authorized_operations,
                scope_selector=scope_selector,
            )

        return MaterializationDependencies(
            store=owner._store,
            admission=MaterializationAdmission(
                active_scope_names=lambda: tuple(owner._active_scopes),
                ensure_no_interrupted_lifecycle=owner._ensure_no_interrupted_lifecycle,
                ensure_no_open_operation=owner._ensure_no_open_operation,
                readiness_admission=readiness_admission,
            ),
            state=FileMaterializationState(owner._repo_path),
            materializer_source=SubstrateMaterializerSource(owner._lifecycle_substrates),
            session_id=owner._session_id,
            workspace=workspace,
            patch_guard=owner._patch_manager.guard,
            ground=_VcsCoreGroundScopeAccess(owner),
            is_external_workspace_path_admitted=self._is_external_workspace_path_admitted,
            coordination_cursors=coordination_cursors,
            advance_coordination_target=advance_coordination_target,
        )

    def _is_external_workspace_path_admitted(self, path: Path) -> bool:
        claim = self._owner._lookup_claim(path)
        return claim is not None and claim.policy in {"exclusive", "authoritative_suppress_fs"}

    @contextmanager
    def _recovery_session_lock(self) -> Iterator[None]:
        owner = self._owner
        if self._session_lock_matches():
            yield
            return
        acquire_session_lock(owner._repo_path, owner._session_id)
        try:
            yield
        finally:
            release_session_lock(owner._repo_path, owner._session_id)

    def _session_lock_matches(self) -> bool:
        owner = self._owner
        lock_path = Path(owner._repo_path) / "session.lock"
        try:
            session_id = lock_path.read_text().splitlines()[0]
        except (OSError, IndexError):
            return False
        return session_id == owner._session_id

    def refresh_carrier_layer_from_world(
        self,
        *,
        scope: ScopeInfo,
        world_oid: str,
        binding: str,
        changed_paths: Sequence[str],
    ) -> None:
        """Synchronize a live filesystem carrier with a published settlement world."""
        if binding != "workspace" or not changed_paths:
            return
        filesystem = self._owner._filesystem_overlay_substrate()
        if filesystem is None:
            return
        from vcs_core._substrate_tree_read import read_substrate_workspace_file

        manager = self._owner._world_storage()
        world = manager.read_world(world_oid)
        try:
            head = world.snapshot.head_for(binding)
        except KeyError as exc:
            raise InvalidRepositoryStateError(
                f"settlement world {world_oid!r} has no carrier binding {binding!r}"
            ) from exc
        substrate = manager.store(head.store_id)
        files = {path: read_substrate_workspace_file(substrate.repo, head.head, path) for path in changed_paths}
        filesystem.refresh_carrier_layer_files(scope.name, files)
