"""Materialization plan computation, execution, and verification."""

from __future__ import annotations

import json
import stat
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from vcs_core._effect_coverage import classified, verify_file_coverage
from vcs_core._errors import VcsCoreError
from vcs_core._substrate_runtime import InternalMaterializerProvider
from vcs_core._upstream import PreflightResult
from vcs_core._workspace_materialization import (
    FrozenWorkspaceInput,
    apply_workspace,
    classify_physical,
    complete_workspace,
    read_checkpoint,
    restore_workspace_input,
    verify_workspace,
)
from vcs_core.types import (
    CheckoutPath,
    CommitInfo,
    DiffSummary,
    FileChange,
    MaterializationPhase,
    MaterializationPlan,
    Status,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    import pygit2

    from vcs_core._physical_files import ExactPhysicalState


PHASE_ORDER = {"auto": 0, "compensable": 1, "none": 2}
PreflightMode = Literal["pure", "recording"]


def _is_operation_boundary_commit(commit: CommitInfo) -> bool:
    return commit.metadata.get("type") in {"OperationStarted", "OperationCompleted", "OperationAborted"}


def _semantic_pending_commit_indices(pending_commits: Sequence[CommitInfo]) -> dict[str, int]:
    indices: dict[str, int] = {}
    semantic_index = 0
    for commit in pending_commits:
        if _is_operation_boundary_commit(commit):
            continue
        indices[commit.oid] = semantic_index
        semantic_index += 1
    return indices


@dataclass(frozen=True)
class MaterializationUnit:
    """Internal executable materialization work item."""

    unit_id: str
    materializer_key: str
    substrate: str
    target_id: str
    reversibility: str
    commit_index: int
    upstream_aware: bool = False
    basis_token: str | None = None
    frontier: str | None = None
    file_changes: tuple[FileChange, ...] = ()
    intents: tuple[dict[str, object], ...] = ()


class MaterializationPlanningStore(Protocol):
    """Store capability required to compute materialization work."""

    def walk_pending(self) -> Sequence[CommitInfo]: ...

    def diff(self) -> DiffSummary: ...

    def status(self) -> Status: ...


@dataclass(frozen=True)
class PlannedMaterialization:
    """Internal plan carrying both units and the public summary DTO."""

    units: tuple[MaterializationUnit, ...]
    plan: MaterializationPlan


@dataclass(frozen=True)
class MaterializationPreflightBlocker:
    """Expected non-ready preflight verdict for a planned materialization unit."""

    unit: MaterializationUnit
    result: PreflightResult

    @property
    def message(self) -> str:
        reason = f": {self.result.reason}" if self.result.reason else ""
        return (
            f"Materialization preflight failed for unit {self.unit.unit_id!r} (status={self.result.status!r}){reason}"
        )


class MaterializationPreflightError(VcsCoreError, RuntimeError):
    """Expected materialization preflight blocker distinct from planner contract bugs."""

    def __init__(self, blockers: tuple[MaterializationPreflightBlocker, ...]) -> None:
        if not blockers:
            msg = "Materialization preflight failed without blockers."
            raise ValueError(msg)
        self.blockers = blockers
        super().__init__(blockers[0].message)


@dataclass(frozen=True)
class MaterializationAssessment:
    """Materialization plan plus expected preflight blockers, without applying units."""

    planned: PlannedMaterialization
    preflight_blockers: tuple[MaterializationPreflightBlocker, ...] = ()


@dataclass(frozen=True)
class VerificationResult:
    """Internal verification verdict for a materialization unit."""

    ok: bool
    reason: str | None = None


class InternalMaterializer(Protocol):
    """Internal planner/apply seam for substrate-specific push work."""

    materializer_key: str

    def collect_units(
        self,
        *,
        pending_commits: Sequence[CommitInfo],
        diff: DiffSummary,
        status: Status,
    ) -> Sequence[MaterializationUnit]: ...

    def apply_units(self, units: Sequence[MaterializationUnit]) -> None: ...


@runtime_checkable
class InternalPreflightProvider(Protocol):
    """Preflight hook required for upstream-aware materialization units."""

    def preflight_units(
        self,
        units: Sequence[MaterializationUnit],
        *,
        mode: PreflightMode = "pure",
    ) -> Mapping[str, PreflightResult]: ...


@runtime_checkable
class InternalRunArtifactProvider(Protocol):
    """Optional hook for preparing recovery artifacts before push side effects."""

    def prepare_run_artifacts(
        self,
        units: Sequence[MaterializationUnit],
        *,
        run_directory: Path,
    ) -> Mapping[str, Mapping[str, object]]: ...


@runtime_checkable
class InternalVerificationProvider(Protocol):
    """Optional hook for verify-oriented crash recovery."""

    def verify_units(
        self,
        units: Sequence[MaterializationUnit],
        *,
        run_state: Mapping[str, Mapping[str, object]],
        run_directory: Path,
    ) -> Mapping[str, VerificationResult]: ...


@runtime_checkable
class InternalRunRestorationProvider(Protocol):
    """Restore original materialization units from the durable run, without replanning."""

    def restore_units(
        self, *, run_state: Mapping[str, Mapping[str, object]], run_directory: Path
    ) -> Sequence[MaterializationUnit]: ...


@runtime_checkable
class InternalCompletionProvider(Protocol):
    """Publish exact completion evidence after all planned physical work verifies."""

    def complete_units(self, *, run_state: Mapping[str, Mapping[str, object]]) -> None: ...


@runtime_checkable
class InternalWorkspacePathProvider(Protocol):
    """Paths whose exact physical baseline/target checks belong to their materializer."""

    def admitted_workspace_paths(self) -> frozenset[Path]: ...


@runtime_checkable
class _WorkspaceMaterializationOwner(Protocol):
    def _materialization_input(self) -> FrozenWorkspaceInput: ...

    @property
    def _materialization_workspace(self) -> Path: ...

    @property
    def _materialization_repository(self) -> pygit2.Repository: ...


class _FilesystemMaterializer:
    """Filesystem materializer with frozen original input and verified completion."""

    materializer_key = "builtin:filesystem"

    def __init__(self, substrate: object | None = None) -> None:
        self._substrate = substrate
        self.checkout: tuple[CheckoutPath, ...] = ()
        self.visibility: dict[str, object] = {}
        self._frozen: FrozenWorkspaceInput | None = None
        self._run_state: dict[str, dict[str, object]] = {}
        self._run_directory: Path | None = None

    def collect_units(
        self,
        *,
        pending_commits: Sequence[CommitInfo],
        diff: DiffSummary,
        status: Status,
    ) -> Sequence[MaterializationUnit]:
        del status
        if isinstance(self._substrate, _WorkspaceMaterializationOwner):
            self._frozen = self._substrate._materialization_input()
            verify_file_coverage(self._frozen, files_only=False)
            from vcs_core._workspace_external import ExternalWorkspace, git_visibility

            workspace = self._substrate._materialization_workspace
            observed: dict[str, ExactPhysicalState] = {}
            states = classify_physical(workspace, self._frozen, observed=observed)

            def action(path: str) -> str:
                if states[path] == "target":
                    return "matching"
                if path not in target:
                    return "delete"
                return "create" if observed[path].kind == "absent" else "replace"

            target = self._frozen.target_modes()
            self.checkout = tuple(
                CheckoutPath(change.path, change.status, action(change.path)) for change in self._frozen.changes()
            )
            if ExternalWorkspace(workspace).git_workspace is not None:
                self.visibility = git_visibility(workspace, target)
            _, baseline = read_checkpoint(self._frozen.repo, self._frozen.baseline_oid)
            previous = baseline["identity"]
            assert isinstance(previous, dict)
            if (
                previous.get("source_kind") == "initialized-baseline"
                and self._frozen.identity.get("source_kind") == "initial-scalar"
                and previous.get("tree_oid") == self._frozen.identity.get("tree_oid")
            ):
                return ()
            if all(previous.get(key) == value for key, value in self._frozen.identity.items() if key != "world_oid"):
                return ()
            changes = self._frozen.changes()
            index = 0
            if diff.files:
                index = self._commit_index(pending_commits, diff=diff)
            return (self._unit(self._frozen, commit_index=index, changes=changes),)
        if not diff.files:
            return ()

        return (
            MaterializationUnit(
                unit_id="filesystem:workspace",
                materializer_key=self.materializer_key,
                substrate="filesystem",
                target_id="workspace",
                reversibility="auto",
                commit_index=self._commit_index(pending_commits, diff=diff),
                file_changes=tuple(diff.files),
            ),
        )

    def apply_units(self, units: Sequence[MaterializationUnit]) -> None:
        if isinstance(self._substrate, _WorkspaceMaterializationOwner):
            frozen = self._require_frozen(units)
            self._validate_run_artifact()
            apply_workspace(self._substrate._materialization_workspace, frozen, run_directory=self._run_directory)
            return
        if self._substrate is None:
            return
        materialize_workspace = getattr(self._substrate, "materialize_workspace", None)
        if materialize_workspace is None:
            msg = "Filesystem substrate does not provide planner-owned workspace materialization."
            raise RuntimeError(msg)
        materialize_workspace()

    @staticmethod
    def _unit(
        frozen: FrozenWorkspaceInput, *, commit_index: int = 0, changes: tuple[FileChange, ...] | None = None
    ) -> MaterializationUnit:
        return MaterializationUnit(
            unit_id=frozen.unit_id,
            materializer_key="builtin:filesystem",
            substrate="filesystem",
            target_id=str(frozen.identity["tree_oid"]),
            reversibility="auto",
            commit_index=commit_index,
            file_changes=frozen.changes() if changes is None else changes,
        )

    def _require_frozen(self, units: Sequence[MaterializationUnit]) -> FrozenWorkspaceInput:
        if self._frozen is None or tuple(unit.unit_id for unit in units) != (self._frozen.unit_id,):
            raise RuntimeError("Filesystem materialization units disagree with the frozen original input.")
        return self._frozen

    def preflight_units(
        self, units: Sequence[MaterializationUnit], *, mode: PreflightMode = "pure"
    ) -> Mapping[str, PreflightResult]:
        del mode
        if isinstance(self._substrate, _WorkspaceMaterializationOwner):
            classify_physical(self._substrate._materialization_workspace, self._require_frozen(units))
        return {}

    def prepare_run_artifacts(
        self, units: Sequence[MaterializationUnit], *, run_directory: Path
    ) -> Mapping[str, Mapping[str, object]]:
        if not isinstance(self._substrate, _WorkspaceMaterializationOwner):
            raise NotImplementedError("Filesystem materialization requires an explicit workspace owner.")
        if self._frozen is None:
            self._frozen = self._substrate._materialization_input()
        frozen = self._require_frozen(units)
        state = frozen.retain(run_id=run_directory.name)
        run_directory.mkdir(parents=True, exist_ok=True)
        (run_directory / "workspace-input.json").write_text(json.dumps(state, sort_keys=True))
        self._run_state = {frozen.unit_id: state}
        self._run_directory = run_directory
        self._frozen = restore_workspace_input(self._substrate._materialization_repository, state)
        self._frozen.prepare_attempts(run_directory, self._substrate._materialization_workspace)
        return self._run_state

    def restore_units(
        self, *, run_state: Mapping[str, Mapping[str, object]], run_directory: Path
    ) -> Sequence[MaterializationUnit]:
        if not isinstance(self._substrate, _WorkspaceMaterializationOwner) or len(run_state) != 1:
            raise NotImplementedError("Cannot restore filesystem materialization without its original workspace owner.")
        unit_id, raw_state = next(iter(run_state.items()))
        state = dict(raw_state)
        frozen = restore_workspace_input(self._substrate._materialization_repository, state)
        if frozen.unit_id != unit_id:
            raise RuntimeError("Filesystem run unit disagrees with its frozen target identity.")
        self._frozen = frozen
        self._run_state = {unit_id: state}
        self._run_directory = run_directory
        self._validate_run_artifact()
        return (self._unit(frozen),)

    def _validate_run_artifact(self) -> None:
        if self._frozen is None or self._run_directory is None:
            raise RuntimeError("Filesystem effects require prepared original run artifacts.")
        from vcs_core._errors import InvalidRepositoryStateError

        artifact_path = self._run_directory / "workspace-input.json"
        # A missing duplicate is admissible only after proved completion. Links and other
        # existing non-regular artifacts are corrupt input, including dangling links.
        try:
            for directory in (self._run_directory.parent, self._run_directory):
                try:
                    directory_mode = directory.lstat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(directory_mode):
                    raise InvalidRepositoryStateError("Original filesystem run artifact directory is unsafe.")
            try:
                artifact_mode = artifact_path.lstat().st_mode
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(artifact_mode):
                    raise InvalidRepositoryStateError("Original filesystem run artifact is not a regular file.")
            artifact = json.loads(artifact_path.read_text())
        except FileNotFoundError as exc:
            from vcs_core._workspace_materialization import verify_completed_workspace

            # Directory cleanup may have removed this duplicate descriptor before
            # failing. The ledger and immutable checkpoint still prove exact input,
            # and both published cursors end writing authority even after later edits.
            if isinstance(self._substrate, _WorkspaceMaterializationOwner) and verify_completed_workspace(
                self._substrate._materialization_repository,
                self._run_state[self._frozen.unit_id],
                self._substrate._materialization_workspace,
            ):
                return
            raise InvalidRepositoryStateError("Original filesystem run artifact is missing before completion.") from exc
        except (OSError, ValueError) as exc:
            raise InvalidRepositoryStateError("Original filesystem run artifact is missing or unreadable.") from exc
        if artifact != self._run_state[self._frozen.unit_id]:
            raise RuntimeError("Filesystem run artifact disagrees with the recorded original input.")

    def verify_units(
        self,
        units: Sequence[MaterializationUnit],
        *,
        run_state: Mapping[str, Mapping[str, object]],
        run_directory: Path,
    ) -> Mapping[str, VerificationResult]:
        frozen = self._require_frozen(units)
        if dict(run_state) != self._run_state:
            raise RuntimeError("Filesystem run state disagrees with its original input.")
        if self._run_directory != run_directory:
            raise RuntimeError("Filesystem run artifact directory disagrees with its original run.")
        self._validate_run_artifact()
        if not isinstance(self._substrate, _WorkspaceMaterializationOwner):
            raise NotImplementedError("Filesystem verification requires a workspace owner.")
        verify_workspace(self._substrate._materialization_workspace, frozen)
        return {frozen.unit_id: VerificationResult(ok=True)}

    def complete_units(self, *, run_state: Mapping[str, Mapping[str, object]]) -> None:
        if not isinstance(self._substrate, _WorkspaceMaterializationOwner):
            raise NotImplementedError("Filesystem completion requires a workspace owner.")
        for state in run_state.values():
            complete_workspace(
                self._substrate._materialization_repository, dict(state), self._substrate._materialization_workspace
            )

    def admitted_workspace_paths(self) -> frozenset[Path]:
        if self._frozen is None or not isinstance(self._substrate, _WorkspaceMaterializationOwner):
            return frozenset()
        baseline, target = self._frozen.files()
        # The selected history may import a new physical file and subsequently
        # delete it. Its verified precondition is then the only record of the path.
        verified = set(baseline) | set(target) | set(self._frozen.checkout())
        workspace = self._substrate._materialization_workspace
        return frozenset(workspace / path for path in verified) | self._frozen.owned_staging(workspace)

    @staticmethod
    def _commit_index(pending_commits: Sequence[CommitInfo], *, diff: DiffSummary) -> int:
        semantic_indices = _semantic_pending_commit_indices(pending_commits)
        for commit in pending_commits:
            if commit.metadata.get("substrate") != "filesystem":
                continue
            if commit.metadata.get("type") not in {
                "FileCreate",
                "FilePatch",
                "FileDelete",
                "WorkspaceBaselineAdopt",
            }:
                continue
            return semantic_indices[commit.oid]
        if diff.files:
            msg = "Pending workspace diff could not be ordered because no filesystem planning commit was found."
            raise RuntimeError(msg)
        return 0


DEFAULT_MATERIALIZERS: tuple[InternalMaterializer, ...] = (_FilesystemMaterializer(),)


def build_materializers(
    substrates: Sequence[object] | None = None,
) -> tuple[InternalMaterializer, ...]:
    """Build the authoritative materializer set for the active substrates."""
    materializers: list[InternalMaterializer] = []
    if substrates is not None:
        for substrate in substrates:
            if not isinstance(substrate, InternalMaterializerProvider):
                continue
            materializers.extend(substrate.materializers())

    return tuple(materializers)


def _normalize_materializers(
    materializers: Sequence[InternalMaterializer] | None = None,
) -> dict[str, InternalMaterializer]:
    materializer_map: dict[str, InternalMaterializer] = {}
    source = DEFAULT_MATERIALIZERS if materializers is None else materializers
    for materializer in source:
        key = materializer.materializer_key
        if key in materializer_map:
            msg = f"Duplicate materializer registration for key {key!r}."
            raise ValueError(msg)
        materializer_map[key] = materializer
    return materializer_map


def _required_materializer_keys(pending_commits: Sequence[CommitInfo]) -> dict[str, list[str]]:
    required: dict[str, list[str]] = {}
    for commit in pending_commits:
        key = commit.metadata.get("materializer_key")
        if key is None:
            continue
        if not isinstance(key, str):
            msg = f"Pending commit {commit.oid[:12]} has non-string materializer_key metadata."
            raise RuntimeError(msg)  # noqa: TRY004
        required.setdefault(key, []).append(commit.oid)
    return required


def _validate_required_materializers(
    pending_commits: Sequence[CommitInfo],
    *,
    diff: DiffSummary,
    materializers: dict[str, InternalMaterializer],
) -> None:
    if diff.files and _FilesystemMaterializer.materializer_key not in materializers:
        msg = (
            "Pending filesystem materialization requires unavailable materializer "
            f"{_FilesystemMaterializer.materializer_key!r}."
        )
        raise RuntimeError(msg)

    required = _required_materializer_keys(pending_commits)
    missing = sorted(key for key in required if key not in materializers)
    if not missing:
        return

    key = missing[0]
    sample_oids = ", ".join(oid[:8] for oid in required[key][:3])
    msg = f"Pending materialization requires unavailable materializer {key!r} (commits: {sample_oids})."
    raise RuntimeError(msg)


def _order_units(units: Sequence[MaterializationUnit]) -> tuple[MaterializationUnit, ...]:
    return tuple(
        sorted(
            units,
            key=lambda unit: (
                PHASE_ORDER.get(unit.reversibility, len(PHASE_ORDER)),
                unit.commit_index,
                unit.unit_id,
            ),
        )
    )


def _validate_upstream_basis_contract(units: Sequence[MaterializationUnit]) -> None:
    grouped_basis_tokens: dict[tuple[str, str, str], set[str]] = {}
    for unit in units:
        if not unit.upstream_aware:
            continue
        if unit.frontier is None:
            msg = f"Upstream-aware unit {unit.unit_id!r} is missing a frontier."
            raise RuntimeError(msg)
        if unit.basis_token is None:
            msg = f"Upstream-aware unit {unit.unit_id!r} is missing a basis_token."
            raise RuntimeError(msg)
        grouped_basis_tokens.setdefault(
            (unit.materializer_key, unit.target_id, unit.frontier),
            set(),
        ).add(unit.basis_token)

    for (materializer_key, target_id, frontier), basis_tokens in grouped_basis_tokens.items():
        if len(basis_tokens) == 1:
            continue
        msg = (
            "Upstream-aware materialization requires exactly one basis_token per "
            f"(materializer_key, target_id, frontier). Got {len(basis_tokens)} for "
            f"{materializer_key!r}, {target_id!r}, frontier={frontier!r}."
        )
        raise RuntimeError(msg)


def _run_preflight(
    units: Sequence[MaterializationUnit],
    *,
    materializers: Mapping[str, InternalMaterializer],
    mode: PreflightMode,
) -> tuple[MaterializationPreflightBlocker, ...]:
    _validate_upstream_basis_contract(units)

    grouped_units: dict[str, list[MaterializationUnit]] = {}
    for unit in units:
        grouped_units.setdefault(unit.materializer_key, []).append(unit)

    blockers: list[MaterializationPreflightBlocker] = []
    for materializer_key, batch in grouped_units.items():
        materializer = materializers[materializer_key]
        requires_preflight = any(unit.upstream_aware for unit in batch)
        if not isinstance(materializer, InternalPreflightProvider):
            if requires_preflight:
                msg = (
                    "Upstream-aware materialization requires a preflight-capable materializer. "
                    f"Missing preflight support for {materializer_key!r}."
                )
                raise RuntimeError(msg)
            continue
        results = materializer.preflight_units(tuple(batch), mode=mode)
        for unit in batch:
            result = results.get(unit.unit_id)
            if result is None:
                if unit.upstream_aware:
                    msg = (
                        "Materialization preflight must return a verdict for every "
                        f"upstream-aware unit. Missing result for {unit.unit_id!r}."
                    )
                    raise RuntimeError(msg)
                result = PreflightResult(status="ready")
            if result.ok:
                continue
            blockers.append(MaterializationPreflightBlocker(unit=unit, result=result))
    return tuple(blockers)


def _summarize_units(units: Sequence[MaterializationUnit], *, status: Status) -> MaterializationPlan:
    phases: list[MaterializationPhase] = []
    for reversibility in ("auto", "compensable", "none"):
        phase_units = [unit for unit in units if unit.reversibility == reversibility]
        if not phase_units:
            continue
        file_changes: list[FileChange] = []
        intents: list[dict[str, object]] = []
        for unit in phase_units:
            file_changes.extend(unit.file_changes)
            intents.extend(unit.intents)
        phases.append(
            MaterializationPhase(
                reversibility=reversibility,
                file_changes=file_changes,
                intents=intents,
            )
        )
    return MaterializationPlan(phases=phases, commits_ahead=status.commits_ahead)


def prepare_run_artifacts(
    planned: PlannedMaterialization,
    *,
    materializers: Sequence[InternalMaterializer] | None = None,
    run_directory: Path,
) -> dict[str, dict[str, object]]:
    """Prepare durable recovery artifacts before push side effects begin."""
    materializer_map = _normalize_materializers(materializers)
    grouped_units: dict[str, list[MaterializationUnit]] = {}
    for unit in planned.units:
        grouped_units.setdefault(unit.materializer_key, []).append(unit)

    unit_state: dict[str, dict[str, object]] = {}
    for materializer_key, batch in grouped_units.items():
        materializer = materializer_map[materializer_key]
        if not isinstance(materializer, InternalRunArtifactProvider):
            continue
        prepared = materializer.prepare_run_artifacts(tuple(batch), run_directory=run_directory)
        for unit_id, state in prepared.items():
            unit_state[unit_id] = dict(state)
    return unit_state


def _validate_coverage(pending: Sequence[CommitInfo], units: Sequence[MaterializationUnit]) -> None:
    """Require an exact resource and commit match, before the first preflight effect."""
    from collections import Counter

    if len({unit.unit_id for unit in units}) != len(units):
        raise RuntimeError("Duplicate materialization unit identity.")
    expected: Counter[tuple[str, str, str]] = Counter()
    actual: Counter[tuple[str, str, str]] = Counter()
    for commit in pending:
        metadata = commit.metadata
        key = metadata.get("materializer_key")
        if classified(metadata, files_only=False):
            continue
        if key == "builtin:filesystem" or key is None:
            raise RuntimeError(f"Unknown or unowned effect {commit.oid}. Cannot prove materialization coverage.")
        target = metadata.get("target_id")
        if not isinstance(key, str) or not key or not isinstance(target, str) or not target:
            raise RuntimeError(f"Pending effect {commit.oid} lacks a durable resource identity.")
        expected[key, target, commit.oid] += 1
    for unit in units:
        for intent in unit.intents:
            oid = intent.get("commit_oid")
            if not isinstance(oid, str) or intent.get("target_id", unit.target_id) != unit.target_id:
                raise RuntimeError(f"Unbound intent in unit {unit.unit_id}.")
            actual[unit.materializer_key, unit.target_id, oid] += 1
    if actual != expected:
        raise RuntimeError(
            "Materialization coverage differs from pending effects. Verify resource and commit identities."
        )


def assess_materialization(
    store: MaterializationPlanningStore,
    *,
    materializers: Sequence[InternalMaterializer] | None = None,
    skip_preflight: bool = False,
    preflight_mode: PreflightMode = "pure",
) -> MaterializationAssessment:
    """Build the internal materialization plan and collect expected preflight blockers."""
    pending_commits = store.walk_pending()
    diff = store.diff()
    status = store.status()

    materializer_map = _normalize_materializers(materializers)
    _validate_required_materializers(
        pending_commits,
        diff=diff,
        materializers=materializer_map,
    )

    units: list[MaterializationUnit] = []
    for materializer in materializer_map.values():
        units.extend(
            materializer.collect_units(
                pending_commits=pending_commits,
                diff=diff,
                status=status,
            )
        )

    _validate_coverage(pending_commits, units)
    ordered_units = _order_units(units)
    preflight_blockers: tuple[MaterializationPreflightBlocker, ...] = ()
    if not skip_preflight:
        preflight_blockers = _run_preflight(ordered_units, materializers=materializer_map, mode=preflight_mode)
    summary = _summarize_units(ordered_units, status=status)
    files = materializer_map.get("builtin:filesystem")
    if isinstance(files, _FilesystemMaterializer):
        summary = replace(summary, checkout=files.checkout, git=files.visibility)
    planned = PlannedMaterialization(units=ordered_units, plan=summary)
    return MaterializationAssessment(planned=planned, preflight_blockers=preflight_blockers)


def plan_materialization(
    store: MaterializationPlanningStore,
    *,
    materializers: Sequence[InternalMaterializer] | None = None,
    skip_preflight: bool = False,
    preflight_mode: PreflightMode = "pure",
) -> PlannedMaterialization:
    """Build the internal materialization units and public plan summary."""
    assessment = assess_materialization(
        store,
        materializers=materializers,
        skip_preflight=skip_preflight,
        preflight_mode=preflight_mode,
    )
    if assessment.preflight_blockers:
        raise MaterializationPreflightError(assessment.preflight_blockers)
    return assessment.planned


def apply_materialization(
    planned: PlannedMaterialization,
    *,
    materializers: Sequence[InternalMaterializer] | None = None,
    on_units_completed: Callable[[Sequence[MaterializationUnit]], None] | None = None,
) -> None:
    """Apply materialization units in planner order."""
    materializer_map = _normalize_materializers(materializers)
    batch: list[MaterializationUnit] = []
    current_key: str | None = None

    def flush() -> None:
        if not batch or current_key is None:
            return
        materializer = materializer_map.get(current_key)
        if materializer is None:
            unit = batch[0]
            msg = f"Materialization unit {unit.unit_id!r} requires unavailable materializer {unit.materializer_key!r}."
            raise RuntimeError(msg)
        materializer.apply_units(tuple(batch))
        if on_units_completed is not None:
            on_units_completed(tuple(batch))

    for unit in planned.units:
        if current_key is None:
            current_key = unit.materializer_key
        if unit.materializer_key != current_key:
            flush()
            batch = []
            current_key = unit.materializer_key
        batch.append(unit)
    flush()


def verify_materialization(
    planned: PlannedMaterialization,
    *,
    materializers: Sequence[InternalMaterializer] | None = None,
    run_state: Mapping[str, Mapping[str, object]],
    run_directory: Path,
) -> None:
    """Verify that previously-started materialization completed successfully."""
    materializer_map = _normalize_materializers(materializers)
    grouped_units: dict[str, list[MaterializationUnit]] = {}
    for unit in planned.units:
        grouped_units.setdefault(unit.materializer_key, []).append(unit)

    for materializer_key, batch in grouped_units.items():
        materializer = materializer_map.get(materializer_key)
        if materializer is None:
            unit = batch[0]
            msg = f"Materialization unit {unit.unit_id!r} requires unavailable materializer {unit.materializer_key!r}."
            raise RuntimeError(msg)
        if not isinstance(materializer, InternalVerificationProvider):
            raise NotImplementedError(
                f"Materialization verification requires a verify-capable materializer for {materializer_key!r}."
            )
        results = materializer.verify_units(
            tuple(batch),
            run_state=run_state,
            run_directory=run_directory,
        )
        for unit in batch:
            result = results.get(unit.unit_id)
            if result is None:
                msg = f"Materialization verification is missing a verdict for {unit.unit_id!r}."
                raise RuntimeError(msg)
            if result.ok:
                continue
            reason = f": {result.reason}" if result.reason else ""
            raise RuntimeError(f"Materialization verification failed for unit {unit.unit_id!r}{reason}")


def compute_materialization_plan(store: MaterializationPlanningStore) -> MaterializationPlan:
    """Backward-compatible public summary over the internal planner."""
    return plan_materialization(store).plan
