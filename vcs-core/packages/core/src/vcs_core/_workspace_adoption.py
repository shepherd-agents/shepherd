"""Workspace baseline adoption for initializing filesystem state."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._identity import read_ground_world_id
from vcs_core._workspace_external import (
    ExternalWorkspace,
    ExternalWorkspaceFile,
    validate_relative_path,
)
from vcs_core.store import GROUND_REF, MATERIALIZED_REF, Store
from vcs_core.types import EffectRecord, WorkspaceChange

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core.types import CommitInfo

AdoptionSource = Literal["git-head", "worktree"]

WorkspaceFileState = ExternalWorkspaceFile


@dataclass(frozen=True)
class AdoptionResult:
    """Summary of one baseline adoption recording pass."""

    source: AdoptionSource
    effect_count: int
    oids: tuple[str, ...] = ()


def read_git_head_source(workspace: Path) -> dict[str, WorkspaceFileState]:
    """Read regular files from the workspace Git HEAD tree."""
    return ExternalWorkspace(workspace).read_git_head_source()


def read_worktree_source(workspace: Path) -> dict[str, WorkspaceFileState]:
    """Read regular files from the physical workspace, excluding control dirs."""
    return ExternalWorkspace(workspace).read_worktree_source()


def read_adoption_source(workspace: Path, source: AdoptionSource) -> dict[str, WorkspaceFileState]:
    return ExternalWorkspace(workspace).read_adoption_source(source)


def plan_adoption_effects(
    store: Store,
    source_files: dict[str, WorkspaceFileState],
    *,
    source: AdoptionSource,
) -> tuple[EffectRecord, ...]:
    """Build filesystem effects that make ground exactly match source_files."""
    ground_paths = {path for path, _oid, _mode in store.list_workspace_files(GROUND_REF)}
    selected_paths = sorted(ground_paths | set(source_files))
    workspace_changes: list[WorkspaceChange] = []
    created_count = 0
    patched_count = 0
    deleted_count = 0

    for raw_path in selected_paths:
        path = validate_relative_path(raw_path)
        source_file = source_files.get(path)
        current_content = store.read_workspace_file(GROUND_REF, path)
        current_mode = store.workspace_file_mode(GROUND_REF, path)

        if source_file is None:
            if current_content is not None:
                workspace_changes.append((path, None))
                deleted_count += 1
            continue

        workspace_change: WorkspaceChange = (path, source_file.content, source_file.mode)
        if current_content is None:
            workspace_changes.append(workspace_change)
            created_count += 1
            continue

        if current_content != source_file.content or current_mode != source_file.mode:
            workspace_changes.append(workspace_change)
            patched_count += 1

    return (
        EffectRecord(
            effect_type="WorkspaceBaselineAdopt",
            metadata={
                "source": source,
                "path_count": len(workspace_changes),
                "created_count": created_count,
                "patched_count": patched_count,
                "deleted_count": deleted_count,
            },
            workspace_changes=tuple(workspace_changes),
        ),
    )


def _workspace_change_count(effects: tuple[EffectRecord, ...]) -> int:
    return sum(len(effect.workspace_changes) for effect in effects)


def _ensure_clean_adoption_baseline(store: Store) -> None:
    status = store.status()
    if status.local_changes == 0 and status.commits_ahead == 0:
        return
    raise RuntimeError(
        "Baseline adoption requires ground and materialized to match. "
        "Push, reset, or use a fresh vcs-core repository before adopting workspace state."
    )


def adopt_workspace_baseline(
    store: Store,
    workspace: Path,
    *,
    source: AdoptionSource,
    acknowledge_materialized: bool = True,
) -> AdoptionResult:
    """Record source files as ordinary filesystem effects on ground."""
    external_workspace = ExternalWorkspace(workspace)
    if acknowledge_materialized:
        _ensure_clean_adoption_baseline(store)
    source_files = external_workspace.preflight_adoption(source)
    effects = plan_adoption_effects(store, source_files, source=source)
    effect_count = _workspace_change_count(effects)
    if not effects:
        return AdoptionResult(source=source, effect_count=0)

    world_id = read_ground_world_id(store.repo_path)
    installation = store._installation
    claimed = installation is not None and installation.record.setup_phase == "claimed"
    operation_id = (
        installation.record.operation_id
        if claimed and installation is not None
        else f"filesystem-adopt-{source}-{uuid.uuid4().hex[:8]}"
    )
    op = store.begin_operation(
        GROUND_REF,
        handle_id=operation_id,
        kind="filesystem.adopt",
        world_id=world_id,
        scope_instance_id="ground",
        operation_id=operation_id,
        operation_label=f"filesystem-adopt-{source}",
        metadata={
            "source": source,
            "workspace": os.fspath(workspace),
            "acknowledged_materialized": acknowledge_materialized,
        },
    )

    oids: list[str] = []
    try:
        for effect in effects:
            oids.append(
                store.append_operation_effect(
                    op,
                    effect.effect_type,
                    effect.metadata,
                    workspace_changes=list(effect.workspace_changes),
                    substrate="filesystem",
                )
            )
        oids.append(
            store.finalize_operation(
                op,
                metadata={
                    "source": source,
                    "effect_count": effect_count,
                    "acknowledged_materialized": acknowledge_materialized,
                },
            )
        )
    except Exception:
        # A claimed setup has exclusive ownership and a durable retry identity.
        # Keep any partial operation on its own ref for that exact request.
        if not claimed:
            store.abort_operation(op, metadata={"source": source})
        raise

    _select_workspace_adoption_state(
        store,
        workspace,
        operation_id=operation_id,
        source=source,
        advance_materialized=acknowledge_materialized,
    )

    return AdoptionResult(source=source, effect_count=effect_count, oids=tuple(oids))


def materialized_matches_ground(store: Store) -> bool:
    return str(store._repo.references[GROUND_REF].target) == str(store._repo.references[MATERIALIZED_REF].target)


def _adoption_history(
    store: Store, ref: str, workspace: Path, source: AdoptionSource, operation_id: str
) -> list[CommitInfo]:
    """Accept only prefixes of Init -> start -> one baseline -> completion."""
    history = list(reversed(store.log(ref, max_count=5)))
    expected = ["Init", "OperationStarted", "WorkspaceBaselineAdopt", "OperationCompleted"]
    if (
        not history
        or history[0].parent_oids
        or [entry.metadata.get("type") for entry in history] != expected[: len(history)]
    ):
        raise InvalidRepositoryStateError("Unexpected history in the incomplete adoption.")
    for index, commit in enumerate(history[1:], 1):
        metadata = commit.metadata
        if (
            commit.parent_oids != [history[index - 1].oid]
            or metadata.get("source") != source
            or store._operation_id_from_metadata(metadata) != operation_id
            or (index == 1 and metadata.get("workspace") != os.fspath(workspace))
            or (index != 2 and metadata.get("acknowledged_materialized") is not True)
        ):
            raise InvalidRepositoryStateError("Adoption history disagrees with this setup request.")
    if len(history) > 1:
        result = (
            store.read_visible_operation_history(ref, operation_id=operation_id)
            if ref == GROUND_REF
            else store.read_operation_history(ref)
        )
        if (
            result.summary.kind != "filesystem.adopt"
            or result.summary.world_ref != GROUND_REF
            or result.summary.world_id != read_ground_world_id(store.repo_path)
            or result.summary.anchor_oid != history[-1].oid
            or (len(history) == 4 and result.summary.status != "ok")
        ):
            raise InvalidRepositoryStateError("Unverified adoption operation. Preserve the original setup.")
    return history


def _verify_contents(store: Store, ref: str, files: dict[str, WorkspaceFileState]) -> None:
    if {path: mode for path, _oid, mode in store.list_workspace_files(ref)} != {
        path: value.mode for path, value in files.items()
    } or any(store.read_workspace_file(ref, path) != value.content for path, value in files.items()):
        raise InvalidRepositoryStateError("Recorded adoption does not match the verified inventory.")


def _resume_scalar(
    store: Store,
    workspace: Path,
    source: AdoptionSource,
    operation_id: str,
    files: dict[str, WorkspaceFileState],
    ground: list[CommitInfo],
) -> list[CommitInfo]:
    """Recover only setup's in-flight ref. A published ground tip is never replayed."""
    ref = store.operation_ref(operation_id)
    refs = store.list_operation_refs()
    if len(ground) not in (1, 4) or (refs and refs != [ref]):
        raise InvalidRepositoryStateError("Unexpected operation during initial adoption.")
    if not refs:
        return ground
    staged = _adoption_history(store, ref, workspace, source, operation_id)
    if ground[0].oid != staged[0].oid or (len(ground) > 1 and ground != staged):
        raise InvalidRepositoryStateError("Conflicting setup operation references.")
    if len(staged) == 1:
        # Death between reserving the exact operation ref and writing its start.
        store._repo.references.delete(ref)
        return ground
    if len(staged) > 2:
        _verify_contents(store, ref, files)
    if len(staged) == 4:
        # The terminal commit is already on the operation ref. Only the original
        # fast-forward and removal of its duplicate ref can still be outstanding.
        if len(ground) == 1:
            store._repo.references[GROUND_REF].set_target(store._repo.references[ref].target)
        store._repo.references.delete(ref)
        return staged
    (op,) = store.list_open_operations()
    if op.kind != "filesystem.adopt" or op.base_oid != ground[0].oid or op.scope_ref != GROUND_REF:
        raise InvalidRepositoryStateError("Cannot resume a foreign setup operation.")
    if len(staged) == 2:
        (effect,) = plan_adoption_effects(store, files, source=source)
        store.append_operation_effect(
            op,
            effect.effect_type,
            effect.metadata,
            workspace_changes=list(effect.workspace_changes),
            substrate="filesystem",
        )
    store.finalize_operation(
        op, metadata={"source": source, "effect_count": len(files), "acknowledged_materialized": True}
    )
    return _adoption_history(store, GROUND_REF, workspace, source, operation_id)


def resume_workspace_adoption(store: Store, workspace: Path, *, source: AdoptionSource) -> AdoptionResult:
    """Resume only the verified claim's own scalar, world and checkpoint handoffs."""
    from vcs_core._workspace_authority import pending_workspace_authority_records
    from vcs_core._workspace_materialization import acknowledge_initial_adoption, read_checkpoint
    from vcs_core.vcscore import VcsCore

    item = store._installation
    if item is None or item.record.setup_phase != "claimed" or item.record.adoption != source:
        raise InvalidRepositoryStateError("Adoption resume requires the original incomplete setup.")
    operation_id = item.record.operation_id
    files = ExternalWorkspace(workspace).preflight_adoption(source)
    _, checkpoint = read_checkpoint(store._repo)
    identity = checkpoint["identity"]
    if not isinstance(identity, dict):
        raise InvalidRepositoryStateError("Missing initial workspace identity.")
    fresh = identity.get("source_kind") == "initialized-baseline"
    ground = _adoption_history(store, GROUND_REF, workspace, source, operation_id)
    if (
        identity.get("source_kind") not in {"initialized-baseline", "selected"}
        or checkpoint["scalar_baseline_oid"] != ground[0].oid
        or checkpoint["scalar_target_oid"] != (ground[0].oid if fresh else ground[-1].oid)
        or str(store._repo.references[MATERIALIZED_REF].target) not in (ground[0].oid, checkpoint["scalar_target_oid"])
    ):
        raise InvalidRepositoryStateError("Inconsistent setup completion evidence.")
    owner = VcsCore(os.fspath(workspace), store=store)
    owner._reconcile_workspace_authority_pins()
    pending = pending_workspace_authority_records(store.repo_path)
    if owner.list_workspace_authority_pending() and len(pending) != 1:
        raise InvalidRepositoryStateError("Unexpected adoption authority evidence.")
    if len(ground) == 1 and (not fresh or pending or owner._selected_workspace_tree() is not None):
        raise InvalidRepositoryStateError("Unexpected initial selection before adoption.")
    if pending:
        (record,) = pending
        if (
            record.operation_id != f"wv_adopt_{operation_id}"
            or record.source_operation_id != operation_id
            or record.driver_command != "adopt-baseline"
            or record.scope_ref != GROUND_REF
            or record.scalar_source_commit != ground[-1].oid
            or not record.advance_materialized
        ):
            raise InvalidRepositoryStateError("Workspace selection belongs to a different operation.")
    ground = _resume_scalar(store, workspace, source, operation_id, files, ground)
    if len(ground) == 1:
        return adopt_workspace_baseline(store, workspace, source=source)
    _verify_contents(store, GROUND_REF, files)
    if pending:
        owner.recover_workspace_authority()
    elif fresh:
        if owner._selected_workspace_tree() is not None:
            raise InvalidRepositoryStateError("Incomplete selection without adoption authority evidence.")
        _select_workspace_adoption_state(
            store, workspace, operation_id=operation_id, source=source, advance_materialized=True
        )
    selected = owner._selected_workspace_tree()
    if (
        selected is None
        or selected.tree_oid != str(store._get_workspace_tree_oid(GROUND_REF))
        or not materialized_matches_ground(store)
        or owner.list_workspace_authority_pending()
    ):
        raise InvalidRepositoryStateError("Incomplete workspace adoption. Preserve setup evidence.")
    acknowledge_initial_adoption(store, workspace)
    return AdoptionResult(source=source, effect_count=len(files), oids=(ground[-2].oid, ground[-1].oid))


def _select_workspace_adoption_state(
    store: Store,
    workspace: Path,
    *,
    operation_id: str,
    source: AdoptionSource,
    advance_materialized: bool,
) -> None:
    from vcs_core.types import ScopeInfo
    from vcs_core.vcscore import VcsCore

    vcscore = VcsCore(os.fspath(workspace), store=store)
    vcscore._select_workspace_state_from_store_required(
        scope=ScopeInfo(
            name="ground",
            ref=GROUND_REF,
            instance_id="ground-adoption",
            creation_oid="",
            world_id=read_ground_world_id(store.repo_path),
        ),
        operation_id=f"wv_adopt_{operation_id}",
        source_operation_id=operation_id,
        driver_command="adopt-baseline",
        message=f"workspace adoption: {source}",
        advance_materialized=advance_materialized,
    )
