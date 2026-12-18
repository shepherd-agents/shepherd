from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, Protocol, cast

from vcs_core._dirty_flag import clear_dirty_flag, read_dirty_flag, write_dirty_flag
from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._materialization_recovery import MaterializationRecoveryState, probe_materialization_recovery_state
from vcs_core._materialization_run import (
    MaterializationRun,
    MaterializationRunPhase,
    clear_materialization_run,
    mark_materialization_units_completed,
    materialization_run_directory,
    read_materialization_run,
    write_materialization_run,
)
from vcs_core._mutation_admission import MutationAdmission
from vcs_core._workspace_external_state import assert_workspace_admissible
from vcs_core.materialization import (
    InternalCompletionProvider,
    InternalRunRestorationProvider,
    InternalWorkspacePathProvider,
    MaterializationAssessment,
    MaterializationPlanningStore,
    apply_materialization,
    assess_materialization,
    build_materializers,
    plan_materialization,
    prepare_run_artifacts,
    verify_materialization,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from vcs_core._query_readiness import ReadinessOperationAuthority
    from vcs_core._workspace_materialization import FrozenWorkspaceInput
    from vcs_core.materialization import (
        InternalMaterializer,
        MaterializationUnit,
        PlannedMaterialization,
        PreflightMode,
    )
    from vcs_core.types import MaterializationPlan, ScopeInfo


@dataclass(frozen=True)
class MaterializationAdmission:
    """Admission checks that gate materialization mutations."""

    active_scope_names: Callable[[], tuple[str, ...]]
    ensure_no_interrupted_lifecycle: Callable[[str], None]
    ensure_no_open_operation: Callable[[str], None]
    # Invoked for side effect (raises if the command class is blocked). Required:
    # the only admission path is readiness (see MutationAdmission.readiness_admission).
    readiness_admission: Callable[[str, str, tuple[ReadinessOperationAuthority, ...], str | None], None]

    def _mutation_admission(self) -> MutationAdmission:
        return MutationAdmission(
            ensure_no_interrupted_lifecycle=self.ensure_no_interrupted_lifecycle,
            ensure_no_open_operation=self.ensure_no_open_operation,
            active_scope_names=self.active_scope_names,
            readiness_admission=self.readiness_admission,
        )

    def require_push_allowed(self) -> None:
        self._mutation_admission().require_push_allowed()

    def require_reset_allowed(self) -> None:
        self._mutation_admission().require_reset_to_materialized_allowed()


class MaterializationStore(MaterializationPlanningStore, Protocol):
    """Store capability required by materialization orchestration."""

    def list_workspace_files(self, ref: str) -> Iterable[tuple[str, str, int]]: ...

    def read_workspace_file(self, ref: str, path: str) -> bytes | None: ...

    def advance_materialized(self) -> None: ...

    def reset_ground_to_materialized(self) -> int: ...


class MaterializerSource(Protocol):
    """Source of currently active materializers."""

    def build(self) -> tuple[InternalMaterializer, ...]: ...


class MaterializationState(Protocol):
    """Durable materialization run/dirty state."""

    def run_directory(self, run_id: str) -> Path: ...

    def probe_recovery_state(self) -> MaterializationRecoveryState: ...

    def read_run(self) -> MaterializationRun | None: ...

    def write_run(self, run: MaterializationRun) -> None: ...

    def mark_units_completed(self, units: Sequence[MaterializationUnit]) -> None: ...

    def read_dirty_flag(self) -> tuple[str, float] | None: ...

    def write_dirty_flag(self, session_id: str) -> None: ...

    def clear(self) -> None: ...


class GroundScopeAccess(Protocol):
    """Access to the temporary ground scope used during verify recovery."""

    def get(self) -> ScopeInfo | None: ...

    def set(self, scope: ScopeInfo | None) -> None: ...

    def make(self) -> ScopeInfo: ...


@dataclass(frozen=True)
class SubstrateMaterializerSource:
    """Build materializers from the currently active substrates."""

    substrates: Sequence[object]

    def build(self) -> tuple[InternalMaterializer, ...]:
        return build_materializers(self.substrates)


@dataclass(frozen=True)
class FileMaterializationState:
    """File-backed materialization state under the repository control directory."""

    repo_path: str

    def run_directory(self, run_id: str) -> Path:
        return materialization_run_directory(self.repo_path, run_id)

    def probe_recovery_state(self) -> MaterializationRecoveryState:
        return probe_materialization_recovery_state(self.repo_path)

    def read_run(self) -> MaterializationRun | None:
        return read_materialization_run(self.repo_path)

    def write_run(self, run: MaterializationRun) -> None:
        write_materialization_run(self.repo_path, run)

    def mark_units_completed(self, units: Sequence[MaterializationUnit]) -> None:
        mark_materialization_units_completed(
            self.repo_path,
            tuple(unit.unit_id for unit in units),
        )

    def read_dirty_flag(self) -> tuple[str, float] | None:
        return read_dirty_flag(self.repo_path)

    def write_dirty_flag(self, session_id: str) -> None:
        write_dirty_flag(self.repo_path, session_id)

    def clear(self) -> None:
        run = self.read_run()
        clear_dirty_flag(self.repo_path)
        if run is not None and any(unit_id.startswith("filesystem:workspace:") for unit_id in run.planned_unit_ids):
            from vcs_core._workspace_materialization import release_run_retention

            release_run_retention(self.repo_path, run.run_id)
        if run is not None and run.phase == MaterializationRunPhase.COMPLETION_PUBLISHED:
            self.write_run(replace(run, phase=MaterializationRunPhase.CLEANUP_COMPLETED))
        clear_materialization_run(self.repo_path)


@dataclass(frozen=True)
class MaterializationDependencies:
    """Explicit VcsCore adapter dependencies for materialization work."""

    store: MaterializationStore
    admission: MaterializationAdmission
    state: MaterializationState
    materializer_source: MaterializerSource
    session_id: str
    workspace: Path
    patch_guard: Callable[[], AbstractContextManager[None]]
    ground: GroundScopeAccess
    is_external_workspace_path_admitted: Callable[[Path], bool] = field(default=lambda _path: False)
    coordination_cursors: Callable[[], tuple[str, str] | None] = field(default=lambda: None)
    advance_coordination_target: Callable[[str, str], None] | None = None


@dataclass(frozen=True)
class MaterializationRecoveryReport:
    """Diagnostic report for materialization recovery execution."""

    mode: Literal["repair", "verify", "force"]
    dirty_present: bool
    run_present: bool
    dirty_validity: str | None
    run_validity: str | None
    advanced_materialized: bool = False
    reset_ground: bool = False
    cleared_dirty: bool = False
    cleared_run: bool = False
    changed_refs: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


class MaterializationCoordinator:
    """Coordinator-owned materialization service."""

    def __init__(self, deps: MaterializationDependencies) -> None:
        self._deps = deps

    def plan_push(self) -> MaterializationPlan:
        return self._plan_push(preflight_mode="pure").plan

    def assess_push(self) -> MaterializationAssessment:
        return self._assess_push(preflight_mode="pure")

    def push(self, *, dry_run: bool = False, up_to: str | None = None) -> MaterializationPlan:
        if up_to is not None:
            raise NotImplementedError(
                "Phase-gated push (up_to) requires multi-substrate intents (R1b). "
                "Use push() without up_to, or push(dry_run=True) to preview."
            )

        planned = self._plan_push(preflight_mode="pure" if dry_run else "recording")
        if dry_run:
            return planned.plan

        with self._guard():
            materializers = self._build_materializers()

            run = self._create_run(planned)
            if (
                not planned.units
                and run.scalar_baseline_oid == run.scalar_target_oid
                and not planned.plan.commits_ahead
            ):
                if self._probe_recovery_state().required:
                    raise InvalidRepositoryStateError("Cannot bypass incomplete materialization.")
                return planned.plan
            run = self._prepare_run(run, planned, materializers)
            self._write_dirty_flag()
            run = replace(run, phase=MaterializationRunPhase.EFFECTS_ATTEMPTED)
            self._write_run(run)

            apply_materialization(
                planned,
                materializers=materializers,
                on_units_completed=self._mark_units_completed,
            )
            self._finalize_run(run, planned, materializers)
            self.clear_materialization_state()
        return planned.plan

    def _plan_push(self, *, preflight_mode: PreflightMode) -> PlannedMaterialization:
        assessment = self._assess_push(preflight_mode=preflight_mode)
        if assessment.preflight_blockers:
            from vcs_core.materialization import MaterializationPreflightError

            raise MaterializationPreflightError(assessment.preflight_blockers)
        return assessment.planned

    def _assess_push(self, *, preflight_mode: PreflightMode) -> MaterializationAssessment:
        self._deps.admission.require_push_allowed()
        with self._guard():
            materializers = self._build_materializers()
            assessment = assess_materialization(
                self._deps.store,
                materializers=materializers,
                preflight_mode=preflight_mode,
            )
            checked_paths = frozenset(
                path
                for materializer in materializers
                if isinstance(materializer, InternalWorkspacePathProvider)
                for path in materializer.admitted_workspace_paths()
            )
            assert_workspace_admissible(
                self._deps.store,
                self._deps.workspace,
                action="materialize",
                is_path_admitted=lambda path: (
                    path in checked_paths or self._deps.is_external_workspace_path_admitted(path)
                ),
            )
            return assessment

    def reset_to_materialized(self) -> int:
        self._deps.admission.require_reset_allowed()
        return self._deps.store.reset_ground_to_materialized()

    def recover_materialization(self, mode: str = "repair") -> MaterializationRecoveryReport:
        recovery_mode = _recovery_mode(mode)
        state = self._probe_recovery_state()
        if not state.required:
            return _recovery_report(recovery_mode, state)

        if state.run.validity != "valid" or state.run.run is None:
            raise InvalidRepositoryStateError(
                "Cannot recover materialization without its original versioned run ledger; "
                "preserve old or corrupt pre-1.0 artifacts for inspection."
            )
        run = state.run.run
        if state.dirty_present and (state.dirty.validity != "valid" or state.dirty.session_id != run.session_id):
            raise InvalidRepositoryStateError("Dirty marker does not identify this materialization run.")
        if "filesystem:workspace" in run.planned_unit_ids:
            raise InvalidRepositoryStateError("Unbound old-format filesystem materialization run cannot be recovered.")
        if run.phase == MaterializationRunPhase.INTENT_RECORDED:
            if state.dirty_present or run.completed_unit_ids or run.unit_state:
                raise InvalidRepositoryStateError("Materialization intent conflicts with recorded progress.")
            # No writer authority was issued. Retire the owned incomplete preparation.
            self.clear_materialization_state()
            return _recovery_report(
                recovery_mode, state, cleared_run=True, warnings=("Unfinished preparation cleared. Retry push.",)
            )
        if any(unit_id.startswith("filesystem:workspace:") for unit_id in run.planned_unit_ids):
            if recovery_mode == "force":
                raise InvalidRepositoryStateError(
                    "Force cannot safely abandon an incomplete filesystem materialization run; original evidence is retained."
                )
            return self._recover_frozen_workspace(run, state, mode=recovery_mode)

        if recovery_mode == "force":
            raise InvalidRepositoryStateError("Cannot force a materialization with unverified external effects.")
        if not run.planned_unit_ids:
            if run.scalar_baseline_oid is None or run.scalar_target_oid is None:
                raise InvalidRepositoryStateError("Missing frozen coordination evidence.")
            if self._deps.coordination_cursors() == (run.scalar_baseline_oid, run.scalar_target_oid):
                materializers = self._build_materializers()
                planned = plan_materialization(self._deps.store, materializers=materializers, skip_preflight=True)
                if planned.units:
                    raise InvalidRepositoryStateError("Unexpected pending effects in a coordination-only run.")
                self._advance_recorded_coordination(run)
            elif self._deps.coordination_cursors() != (run.scalar_target_oid, run.scalar_target_oid):
                raise InvalidRepositoryStateError("Coordination evidence changed during recovery.")
            self.clear_materialization_state()
            return _recovery_report(
                recovery_mode, state, cleared_run=True, cleared_dirty=state.dirty_present, advanced_materialized=True
            )
        return self._recover_materialization_verify(state, mode=recovery_mode)

    def recover_dirty_push(self, mode: str = "repair") -> None:
        self.recover_materialization(mode=mode)

    def _recover_materialization_verify(
        self,
        state: MaterializationRecoveryState,
        *,
        mode: Literal["verify", "repair"],
    ) -> MaterializationRecoveryReport:
        if not state.run_present:
            raise InvalidRepositoryStateError(
                "Cannot verify materialization recovery because the materialization run ledger is missing. "
                "Use mode='repair' or mode='force'."
            )
        if state.run.validity == "corrupt" or state.run.run is None:
            raise InvalidRepositoryStateError(
                "Cannot verify materialization recovery because the materialization run ledger is unreadable. "
                "Use mode='repair' or mode='force'."
            )
        if not state.run.run.planned_unit_ids:
            raise InvalidRepositoryStateError(
                "Cannot verify materialization recovery without a materialization run ledger for a substrate "
                "with external state. Use mode='repair' or mode='force'."
            )
        self._recover_dirty_push_verify(run=state.run.run)
        return _recovery_report(
            mode,
            state,
            advanced_materialized=True,
            cleared_dirty=True,
            cleared_run=True,
            changed_refs=("refs/vcscore/materialized",),
        )

    def _recover_dirty_push_verify(self, *, run: MaterializationRun | None = None) -> None:
        run = run or self._read_run()
        if run is None or not run.planned_unit_ids:
            raise InvalidRepositoryStateError(
                "Verification requires a materialization run ledger for a substrate with external state. "
                "Use mode='repair' or mode='force'."
            )
        temporary_ground = self._ensure_ground()
        try:
            materializers = self._build_materializers()
            planned = plan_materialization(self._deps.store, materializers=materializers, skip_preflight=True)
            current_unit_ids = tuple(unit.unit_id for unit in planned.units)
            if current_unit_ids != run.planned_unit_ids:
                raise RuntimeError(
                    "Materialization verification requires pending units to match the recorded run ledger."
                )
            verify_materialization(
                planned,
                materializers=materializers,
                run_state=run.unit_state,
                run_directory=self._run_directory(run.run_id),
            )
            self._advance_recorded_coordination(run)
            self.clear_materialization_state()
        finally:
            if temporary_ground:
                self._clear_temporary_ground()

    def clear_materialization_state(self) -> None:
        self._deps.state.clear()

    def _guard(self) -> AbstractContextManager[None]:
        return self._deps.patch_guard()

    def _build_materializers(self) -> tuple[InternalMaterializer, ...]:
        return self._deps.materializer_source.build()

    def _create_run(self, planned: PlannedMaterialization) -> MaterializationRun:
        cursors = self._deps.coordination_cursors()
        return MaterializationRun(
            session_id=self._deps.session_id,
            run_id=uuid.uuid4().hex[:12],
            timestamp=time.time(),
            planned_unit_ids=tuple(unit.unit_id for unit in planned.units),
            scalar_baseline_oid=None if cursors is None else cursors[0],
            scalar_target_oid=None if cursors is None else cursors[1],
        )

    def _prepare_run(
        self, run: MaterializationRun, planned: PlannedMaterialization, materializers: Sequence[InternalMaterializer]
    ) -> MaterializationRun:
        run_dir = self._run_directory(run.run_id)
        if run_dir.exists() or run_dir.is_symlink():
            raise InvalidRepositoryStateError("New materialization run collides with existing recovery artifacts.")
        if isinstance(self._deps.state, FileMaterializationState) and any(
            unit.unit_id.startswith("filesystem:workspace:") for unit in planned.units
        ):
            from vcs_core._workspace_materialization import preflight_run_retention

            # This check precedes the unpublished-artifact cleanup region: unknown
            # refs from an earlier run are never owned by this preparation attempt.
            preflight_run_retention(self._deps.state.repo_path, run_id=run.run_id)
        self._write_run(run)
        try:
            unit_state = prepare_run_artifacts(planned, materializers=materializers, run_directory=run_dir)
        except BaseException as exc:
            try:
                self.clear_materialization_state()
            except BaseException as cleanup:  # noqa: BLE001
                exc.add_note(f"Interrupted materialization preparation needs recovery: {cleanup!r}")
            raise
        run = replace(run, unit_state=unit_state, phase=MaterializationRunPhase.INPUTS_PROTECTED)
        self._write_run(run)
        return run

    def _finalize_run(
        self, run: MaterializationRun, planned: PlannedMaterialization, materializers: Sequence[InternalMaterializer]
    ) -> None:
        verify_materialization(
            planned,
            materializers=materializers,
            run_state=run.unit_state,
            run_directory=self._run_directory(run.run_id),
        )
        for materializer in materializers:
            if not isinstance(materializer, InternalCompletionProvider):
                continue
            units = tuple(unit for unit in planned.units if unit.materializer_key == materializer.materializer_key)
            if units:
                states = {unit.unit_id: run.unit_state[unit.unit_id] for unit in units}
                for unit_id, state in states.items():
                    if unit_id.startswith("filesystem:workspace:") and (
                        state.get("scalar_baseline_oid") != run.scalar_baseline_oid
                        or state.get("scalar_target_oid") != run.scalar_target_oid
                    ):
                        raise InvalidRepositoryStateError("Run coordination cursors disagree with frozen workspace.")
                materializer.complete_units(run_state=states)
        self._advance_recorded_coordination(run)
        self._write_run(
            replace(run, completed_unit_ids=run.planned_unit_ids, phase=MaterializationRunPhase.COMPLETION_PUBLISHED)
        )

    def _advance_recorded_coordination(self, run: MaterializationRun) -> None:
        if run.scalar_baseline_oid is not None and run.scalar_target_oid is not None:
            if self._deps.advance_coordination_target is None:
                raise InvalidRepositoryStateError("Materialization has no exact coordination completion capability.")
            self._deps.advance_coordination_target(run.scalar_target_oid, run.scalar_baseline_oid)
        else:
            self._deps.store.advance_materialized()

    def _restored_workspace(
        self,
        run: MaterializationRun,
    ) -> tuple[InternalMaterializer, PlannedMaterialization, FrozenWorkspaceInput, bool, bool]:
        """Verify the same operation, file owner, artifacts and cursors for inspection and repair."""
        if len(run.planned_unit_ids) != 1:
            raise NotImplementedError(
                "Mixed-substrate recovery requires original-input restoration for every planned unit."
            )
        original_state = run.unit_state.get(run.planned_unit_ids[0])
        if original_state is None or (
            original_state.get("scalar_baseline_oid") != run.scalar_baseline_oid
            or original_state.get("scalar_target_oid") != run.scalar_target_oid
            or original_state.get("retention_prefix") != f"refs/vcscore/materialization-runs/{run.run_id}"
        ):
            raise InvalidRepositoryStateError("Run coordination cursors disagree with its frozen workspace target.")
        materializers = self._build_materializers()
        materializer = next((item for item in materializers if item.materializer_key == "builtin:filesystem"), None)
        if materializer is None or not isinstance(materializer, InternalRunRestorationProvider):
            raise NotImplementedError("Original filesystem materialization owner is unavailable.")
        units = tuple(
            materializer.restore_units(run_state=run.unit_state, run_directory=self._run_directory(run.run_id))
        )
        if tuple(unit.unit_id for unit in units) != run.planned_unit_ids:
            raise InvalidRepositoryStateError("Restored materialization units disagree with the original run.")
        from vcs_core.materialization import PlannedMaterialization
        from vcs_core.types import MaterializationPlan

        planned = PlannedMaterialization(units=units, plan=MaterializationPlan(phases=[], commits_ahead=0))
        from vcs_core._workspace_materialization import checkpoint_published
        from vcs_core.store import Store

        if not isinstance(self._deps.store, Store):
            raise InvalidRepositoryStateError("Recovery requires the original workspace store.")
        from vcs_core._effect_coverage import verify_file_coverage
        from vcs_core._workspace_materialization import restore_workspace_input

        frozen = restore_workspace_input(self._deps.store._repo, original_state)
        verify_file_coverage(frozen, files_only=True)
        if frozen.identity.get("attachment_id") != self._deps.store._attachment_id:
            raise InvalidRepositoryStateError("Recovery requires the original checkout attachment.")
        published = checkpoint_published(self._deps.store._repo, original_state)
        cursors = self._deps.coordination_cursors()
        if cursors is None:
            raise InvalidRepositoryStateError("Cannot verify materialization coordination cursors.")
        return materializer, planned, frozen, published, cursors[0] == run.scalar_target_oid

    def _verify_admission(self, materializer: InternalMaterializer, frozen: FrozenWorkspaceInput) -> None:
        from pathlib import Path

        if not isinstance(materializer, InternalWorkspacePathProvider):
            raise InvalidRepositoryStateError("Filesystem owner cannot verify workspace paths.")
        checked = materializer.admitted_workspace_paths()
        assert_workspace_admissible(
            self._deps.store,
            self._deps.workspace,
            action="recover materialization",
            ignore_rule_changed=any(Path(change.path).name == ".gitignore" for change in frozen.changes()),
            is_path_admitted=lambda path: path in checked or self._deps.is_external_workspace_path_admitted(path),
        )

    def inspect_interrupted_push(self) -> MaterializationPlan | None:
        """Observe the original operation without preparing units, taking a session or releasing pins."""
        from vcs_core._workspace_recovery_view import interrupted_plan, unverified_plan

        state = self._probe_recovery_state()
        if not state.required:
            return None
        run = state.run.run
        if state.run.validity != "valid" or run is None:
            return unverified_plan(None, state.run.error or "Missing original materialization ledger.")
        if state.dirty_present and (state.dirty.validity != "valid" or state.dirty.session_id != run.session_id):
            return unverified_plan(run, "The dirty marker does not identify this operation.")
        if "filesystem:workspace" in run.planned_unit_ids:
            return unverified_plan(run, "The original file target is unbound. Preserve the operation.")
        if run.phase == MaterializationRunPhase.INTENT_RECORDED:
            if state.dirty_present or run.completed_unit_ids or run.unit_state:
                return unverified_plan(run, "The intent conflicts with recorded progress.")
            return unverified_plan(run, "Preparation stopped before any effect was authorized.", unused=True)
        if not any(unit.startswith("filesystem:workspace:") for unit in run.planned_unit_ids):
            return unverified_plan(run, "This operation needs verification by its original owner.")
        try:
            with self._guard():
                materializer, _, frozen, published, scalar = self._restored_workspace(run)
                if (not published or not scalar) and run.phase in (
                    MaterializationRunPhase.COMPLETION_PUBLISHED,
                    MaterializationRunPhase.CLEANUP_COMPLETED,
                ):
                    return unverified_plan(run, "Completion phase disagrees with verified cursors.")
                issue = None
                if not (published and scalar):
                    try:
                        self._verify_admission(materializer, frozen)
                    except (RuntimeError, ValueError, OSError) as exc:
                        issue = str(exc)
                return interrupted_plan(
                    run,
                    frozen,
                    self._deps.workspace,
                    published=published,
                    scalar=scalar,
                    admission_issue=issue,
                )
        except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
            return unverified_plan(run, str(exc))

    def _recover_frozen_workspace(
        self, run: MaterializationRun, state: MaterializationRecoveryState, *, mode: Literal["repair", "verify"]
    ) -> MaterializationRecoveryReport:
        with self._guard():
            materializer, planned, frozen, published, scalar = self._restored_workspace(run)
            if published and scalar:
                self.clear_materialization_state()
                return _recovery_report(
                    mode,
                    state,
                    cleared_run=True,
                    cleared_dirty=state.dirty_present,
                    warnings=("Completion verified. Later checkout edits were preserved.",),
                )
            if run.phase in (MaterializationRunPhase.COMPLETION_PUBLISHED, MaterializationRunPhase.CLEANUP_COMPLETED):
                raise InvalidRepositoryStateError("Completion phase disagrees with verified cursors.")
            self._verify_admission(materializer, frozen)
            if mode == "repair" and not published:
                if run.phase == MaterializationRunPhase.INPUTS_PROTECTED:
                    run = replace(run, phase=MaterializationRunPhase.EFFECTS_ATTEMPTED)
                    self._write_run(run)
                apply_materialization(
                    planned, materializers=(materializer,), on_units_completed=self._mark_units_completed
                )
            self._finalize_run(run, planned, (materializer,))
            self.clear_materialization_state()
        return _recovery_report(
            mode,
            state,
            advanced_materialized=True,
            cleared_dirty=state.dirty_present,
            cleared_run=True,
            changed_refs=("refs/vcscore/materialized-workspace", "refs/vcscore/materialized"),
        )

    def _run_directory(self, run_id: str) -> Path:
        return self._deps.state.run_directory(run_id)

    def _probe_recovery_state(self) -> MaterializationRecoveryState:
        return self._deps.state.probe_recovery_state()

    def _read_run(self) -> MaterializationRun | None:
        return self._deps.state.read_run()

    def _write_run(self, run: MaterializationRun) -> None:
        self._deps.state.write_run(run)

    def _mark_units_completed(self, units: Sequence[MaterializationUnit]) -> None:
        self._deps.state.mark_units_completed(units)

    def _read_dirty_flag(self) -> tuple[str, float] | None:
        return self._deps.state.read_dirty_flag()

    def _write_dirty_flag(self) -> None:
        self._deps.state.write_dirty_flag(self._deps.session_id)

    def _ensure_ground(self) -> bool:
        if self._deps.ground.get() is not None:
            return False
        self._deps.ground.set(self._deps.ground.make())
        return True

    def _clear_temporary_ground(self) -> None:
        self._deps.ground.set(None)


def _recovery_mode(mode: str) -> Literal["repair", "verify", "force"]:
    if mode in {"repair", "verify", "force"}:
        return cast("Literal['repair', 'verify', 'force']", mode)
    msg = f"Unknown recovery mode: {mode!r}"
    raise ValueError(msg)


def _recovery_report(
    mode: Literal["repair", "verify", "force"],
    state: MaterializationRecoveryState,
    *,
    advanced_materialized: bool = False,
    reset_ground: bool = False,
    cleared_dirty: bool = False,
    cleared_run: bool = False,
    changed_refs: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
) -> MaterializationRecoveryReport:
    return MaterializationRecoveryReport(
        mode=mode,
        dirty_present=state.dirty_present,
        run_present=state.run_present,
        dirty_validity=state.dirty.validity,
        run_validity=state.run.validity,
        advanced_materialized=advanced_materialized,
        reset_ground=reset_ground,
        cleared_dirty=cleared_dirty,
        cleared_run=cleared_run,
        changed_refs=changed_refs,
        warnings=warnings,
    )
