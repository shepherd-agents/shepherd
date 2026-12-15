"""Frozen workspace inputs, retained completion checkpoints and safe physical replay.

These are filesystem materializer capabilities, not another materialization coordinator.
Selected state supplies the desired input. A separate checkpoint records verified physical
completion; prepared checkpoints remain retained by the existing run ledger's retention refs.
"""

from __future__ import annotations

import hashlib
import json
import stat
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import pygit2

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._pygit2_helpers import require_blob, require_commit, require_tree
from vcs_core._workspace_checkout import CheckoutRequirement, pending_checkout
from vcs_core._workspace_external import ExternalWorkspace, validate_relative_path
from vcs_core.git_store import (
    build_dual_tree,
    build_effect_meta_tree,
    create_commit_with_recovery,
    create_or_update_reference,
    create_signature,
    read_effect_json,
)
from vcs_core.types import FileChange

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core._workspace_snapshot import SelectedWorkspaceTree
    from vcs_core.store import Store

WORKSPACE_CHECKPOINT_REF = "refs/vcscore/materialized-workspace"
_SCHEMA = 1
_TYPE = "WorkspaceMaterializationCheckpoint"
_SUPPORTED_MODES = (pygit2.GIT_FILEMODE_BLOB, pygit2.GIT_FILEMODE_BLOB_EXECUTABLE)
FileState = tuple[bytes, int, str]


def _string(value: dict[str, object], key: str) -> str:
    item = value.get(key)
    if not isinstance(item, str) or not item:
        raise InvalidRepositoryStateError(f"Invalid workspace materialization field: {key}.")
    return item


def _mapping(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise InvalidRepositoryStateError("Invalid workspace materialization descriptor.")
    return cast("dict[str, object]", value)


def descriptor_digest(descriptor: dict[str, object]) -> str:
    """Bind a filesystem unit to its exact source and original completion baseline."""
    return hashlib.sha256(json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validate_scalar_cursor(repo: pygit2.Repository, descriptor: dict[str, object]) -> None:
    """Refuse conflicting coordination completion before any physical or checkpoint effects."""
    baseline = _string(descriptor, "scalar_baseline_oid")
    target = _string(descriptor, "scalar_target_oid")
    try:
        current = str(repo.references["refs/vcscore/materialized"].target)
        for oid in (baseline, target):
            require_commit(repo, pygit2.Oid(hex=oid), context="original materialization coordination cursor")
    except (KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError("Original materialization coordination cursor is unreadable.") from exc
    if current not in (baseline, target):
        raise InvalidRepositoryStateError("Materialized coordination cursor differs from the original run.")


def preflight_run_retention(repo_path: str, *, run_id: str) -> None:
    """Refuse an occupied retention namespace without acquiring or retiring any refs."""
    repo = pygit2.Repository(repo_path)
    prefix = f"refs/vcscore/materialization-runs/{run_id}"
    if any(ref == prefix or ref.startswith(prefix + "/") or prefix.startswith(ref + "/") for ref in repo.references):
        raise InvalidRepositoryStateError("New materialization run collides with existing retention refs.")


def read_tree_files(repo: pygit2.Repository, tree_oid: str) -> dict[str, FileState]:
    """Read all required objects and reject unsupported paths, entries and modes."""
    files: dict[str, FileState] = {}

    def walk(tree: pygit2.Tree, prefix: str = "") -> None:
        for entry in tree:
            if entry.name is None:
                raise InvalidRepositoryStateError("Workspace materialization entry has no path name.")
            path = validate_relative_path(prefix + entry.name)
            if entry.filemode == pygit2.GIT_FILEMODE_TREE:
                walk(require_tree(repo, entry.id, context=path), path + "/")
            elif entry.filemode in _SUPPORTED_MODES:
                blob = require_blob(repo, entry.id, context=path)
                files[path] = (bytes(blob.data), int(entry.filemode), str(entry.id))
            else:
                raise InvalidRepositoryStateError(f"Unsupported workspace materialization entry: {path!r}.")

    try:
        walk(require_tree(repo, pygit2.Oid(hex=tree_oid), context="workspace materialization tree"))
    except (KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError(
            f"Cannot read required materialization objects for {tree_oid!r}: {exc}"
        ) from exc
    return files


def _copy_tree(source: pygit2.Repository, destination: pygit2.Repository, tree_oid: str) -> None:
    def copy(oid: pygit2.Oid) -> None:
        obj = source[oid]
        if isinstance(obj, pygit2.Tree):
            for entry in obj:
                copy(entry.id)
        elif not isinstance(obj, pygit2.Blob):
            raise InvalidRepositoryStateError("Workspace retention encountered an unsupported object.")
        if destination.odb.write(obj.type, obj.read_raw()) != oid:
            raise InvalidRepositoryStateError("Retained workspace object identity changed.")

    copy(pygit2.Oid(hex=tree_oid))


def _write_checkpoint(repo: pygit2.Repository, descriptor: dict[str, object], *, predecessor: str | None) -> str:
    identity = _mapping(descriptor["identity"])
    tree_oid = _string(identity, "tree_oid")
    read_tree_files(repo, tree_oid)
    metadata = {"type": _TYPE, "schema_version": _SCHEMA, **descriptor, "predecessor": predecessor}
    tree = build_dual_tree(repo, pygit2.Oid(hex=tree_oid), build_effect_meta_tree(repo, metadata))
    signature = create_signature("materialization")
    parents = [] if predecessor is None else [pygit2.Oid(hex=predecessor)]
    return str(
        create_commit_with_recovery(repo, None, signature, signature, "workspace completion input\n", tree, parents)
    )


def initialize_workspace_checkpoint(repo: pygit2.Repository, *, tree_oid: str, scalar_oid: str) -> None:
    """Seed only a newly created empty repository's tagged physical baseline."""
    if WORKSPACE_CHECKPOINT_REF in repo.references:
        raise InvalidRepositoryStateError("Workspace completion checkpoint already exists.")
    if read_tree_files(repo, tree_oid):
        raise InvalidRepositoryStateError("Clean initialization requires an empty workspace baseline.")
    identity = {
        "source_kind": "initialized-baseline",
        "binding": "workspace",
        "store_id": "coordination",
        "resource_id": "fs:repo-main",
        "head": scalar_oid,
        "tree_oid": tree_oid,
        "world_oid": None,
    }
    oid = _write_checkpoint(
        repo,
        {"identity": identity, "scalar_baseline_oid": scalar_oid, "scalar_target_oid": scalar_oid},
        predecessor=None,
    )
    create_or_update_reference(repo, WORKSPACE_CHECKPOINT_REF, pygit2.Oid(hex=oid))


def read_checkpoint(repo: pygit2.Repository, oid: str | None = None) -> tuple[str, dict[str, object]]:
    """Validate an exact checkpoint and all retained file contents before materialization."""
    checkpoint, metadata = read_checkpoint_identity(repo, oid)
    read_tree_files(repo, _string(_mapping(metadata["identity"]), "tree_oid"))
    return checkpoint, metadata


def read_checkpoint_identity(repo: pygit2.Repository, oid: str | None = None) -> tuple[str, dict[str, object]]:
    """Verify checkpoint identity without materializing unrequested blobs."""
    try:
        if oid is None:
            oid = str(repo.references[WORKSPACE_CHECKPOINT_REF].target)
        commit = require_commit(repo, pygit2.Oid(hex=oid), context="workspace completion checkpoint")
        metadata = _mapping(read_effect_json(repo, commit))
        if metadata.get("type") != _TYPE or metadata.get("schema_version") != _SCHEMA:
            raise InvalidRepositoryStateError("Unsupported workspace completion checkpoint format.")
        predecessor = metadata.get("predecessor")
        if (predecessor is None and commit.parent_ids) or (
            predecessor is not None and tuple(str(parent) for parent in commit.parent_ids) != (predecessor,)
        ):
            raise InvalidRepositoryStateError("Workspace completion predecessor disagrees with its retained history.")
        identity = _mapping(metadata.get("identity"))
        for key in ("source_kind", "binding", "store_id", "resource_id", "head", "tree_oid"):
            _string(identity, key)
        if identity["source_kind"] not in {"selected", "initialized-baseline", "initial-scalar"}:
            raise InvalidRepositoryStateError("Unsupported workspace completion source kind.")
        entry = commit.tree["workspace"]
        if entry.filemode != pygit2.GIT_FILEMODE_TREE or str(entry.id) != identity["tree_oid"]:
            raise InvalidRepositoryStateError("Workspace checkpoint tree disagrees with its exact input.")
        _string(metadata, "scalar_baseline_oid")
        _string(metadata, "scalar_target_oid")
        return oid, metadata
    except (KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise InvalidRepositoryStateError(
            "Workspace materialization requires a valid versioned completion checkpoint; "
            "reinitialize this pre-1.0 repository instead of reinterpreting old state."
        ) from exc


@dataclass(frozen=True)
class FrozenWorkspaceInput:
    """Original target and baseline, validated before any physical effects."""

    repo: pygit2.Repository
    source_repo: pygit2.Repository
    baseline_oid: str
    descriptor: dict[str, object]

    @property
    def identity(self) -> dict[str, object]:
        return _mapping(self.descriptor["identity"])

    @property
    def unit_id(self) -> str:
        return "filesystem:workspace:" + descriptor_digest({"baseline_oid": self.baseline_oid, **self.descriptor})

    def files(self) -> tuple[dict[str, FileState], dict[str, FileState]]:
        _, baseline = read_checkpoint(self.repo, self.baseline_oid)
        return (
            read_tree_files(self.repo, _string(_mapping(baseline["identity"]), "tree_oid")),
            read_tree_files(self.source_repo, _string(self.identity, "tree_oid")),
        )

    def checkout(self) -> dict[str, CheckoutRequirement]:
        pending = {}
        for path, value in _mapping(self.identity.get("checkout", {})).items():
            requirement = CheckoutRequirement.parse(value)
            if requirement.path != path:
                raise InvalidRepositoryStateError("Frozen local checkout requirement names a different path.")
            pending[path] = requirement
        return pending

    def changes(self) -> tuple[FileChange, ...]:
        baseline, target = self.files()
        pending = self.checkout()
        return tuple(
            FileChange(
                path=path, status="deleted" if path not in target else "added" if path not in baseline else "modified"
            )
            for path in sorted(set(baseline) | set(target) | set(pending))
            if baseline.get(path) != target.get(path)
            or (path in pending and (path not in target or not pending[path].matches(target[path][:2])))
        )

    def retain(self, *, run_id: str) -> dict[str, object]:
        """Copy the required tree closure locally and protect both completion inputs."""
        preflight_run_retention(self.repo.path, run_id=run_id)
        self.files()
        _copy_tree(self.source_repo, self.repo, _string(self.identity, "tree_oid"))
        checkpoint = _write_checkpoint(self.repo, self.descriptor, predecessor=self.baseline_oid)
        prefix = f"refs/vcscore/materialization-runs/{run_id}"
        create_or_update_reference(self.repo, prefix + "/workspace", pygit2.Oid(hex=checkpoint))
        for name in ("scalar_baseline_oid", "scalar_target_oid"):
            oid = _string(self.descriptor, name)
            require_commit(self.repo, pygit2.Oid(hex=oid), context="original materialization coordination cursor")
            create_or_update_reference(self.repo, prefix + "/" + name, pygit2.Oid(hex=oid))
        return {
            "schema_version": _SCHEMA,
            "checkpoint_oid": checkpoint,
            "baseline_checkpoint_oid": self.baseline_oid,
            "retention_prefix": prefix,
            "input_digest": descriptor_digest({"baseline_oid": self.baseline_oid, **self.descriptor}),
            "scalar_baseline_oid": self.descriptor["scalar_baseline_oid"],
            "scalar_target_oid": self.descriptor["scalar_target_oid"],
        }


def plan_workspace_input(store: Store, selected: SelectedWorkspaceTree | None) -> FrozenWorkspaceInput:
    """Freeze desired state and its independent completed baseline at planning time."""
    baseline_oid, baseline = read_checkpoint(store._repo)
    ground = store._repo.references[store.GROUND_REF].peel(pygit2.Commit)
    materialized = store._repo.references[store.MAT_REF].peel(pygit2.Commit)
    if selected is None:
        tree_oid = store._get_workspace_tree_oid(store.GROUND_REF)
        if tree_oid is None:
            raise InvalidRepositoryStateError("Initial scalar workspace has no readable tree.")
        identity: dict[str, object] = {
            "source_kind": "initial-scalar",
            "binding": "workspace",
            "store_id": "coordination",
            "resource_id": "fs:repo-main",
            "head": str(ground.id),
            "tree_oid": str(tree_oid),
            "world_oid": None,
        }
        source_repo = store._repo
    else:
        identity = {
            "source_kind": "selected",
            "binding": selected.binding,
            "store_id": selected.store_id,
            "resource_id": selected.resource_id,
            "head": selected.head,
            "tree_oid": selected.tree_oid,
            "world_oid": selected.world_oid,
        }
        source_repo = selected.repo
    previous = _mapping(baseline["identity"])
    if any(previous[key] != identity[key] for key in ("binding", "resource_id")):
        raise InvalidRepositoryStateError("Selected workspace resource differs from its completed physical baseline.")
    if selected is not None and (pending := pending_checkout(selected, previous.get("world_oid"))):
        identity["checkout"] = pending
    return FrozenWorkspaceInput(
        store._repo,
        source_repo,
        baseline_oid,
        {"identity": identity, "scalar_baseline_oid": str(materialized.id), "scalar_target_oid": str(ground.id)},
    )


def restore_workspace_input(repo: pygit2.Repository, state: dict[str, object]) -> FrozenWorkspaceInput:
    """Restore only recorded protected objects; current selected state is irrelevant."""
    if state.get("schema_version") != _SCHEMA:
        raise InvalidRepositoryStateError("Unsupported frozen filesystem run format.")
    checkpoint = _string(state, "checkpoint_oid")
    baseline_oid = _string(state, "baseline_checkpoint_oid")
    _, metadata = read_checkpoint(repo, checkpoint)
    if metadata.get("predecessor") != baseline_oid:
        raise InvalidRepositoryStateError("Frozen workspace predecessor disagrees with its run.")
    descriptor = {key: metadata[key] for key in ("identity", "scalar_baseline_oid", "scalar_target_oid")}
    frozen = FrozenWorkspaceInput(repo, repo, baseline_oid, descriptor)
    for key in ("scalar_baseline_oid", "scalar_target_oid"):
        if _string(state, key) != descriptor[key]:
            raise InvalidRepositoryStateError("Frozen scalar cursor disagrees with its workspace input.")
    if frozen.unit_id.removeprefix("filesystem:workspace:") != _string(state, "input_digest"):
        raise InvalidRepositoryStateError("Frozen workspace input digest disagrees with its run.")
    prefix = _string(state, "retention_prefix")
    if not prefix.startswith("refs/vcscore/materialization-runs/") or "/../" in prefix:
        raise InvalidRepositoryStateError("Invalid workspace materialization retention identity.")
    current_oid, _current = read_checkpoint(repo)
    if current_oid not in (baseline_oid, checkpoint):
        raise InvalidRepositoryStateError("Workspace completion cursor moved away from the original run.")
    _validate_scalar_cursor(repo, descriptor)
    try:
        workspace_ref = prefix + "/workspace"
        if workspace_ref not in repo.references:
            if current_oid != checkpoint:
                raise InvalidRepositoryStateError("Frozen workspace retention is missing before completion.")
        elif str(repo.references[workspace_ref].target) != checkpoint:
            raise InvalidRepositoryStateError("Frozen workspace retention ref changed its target.")
        for key in ("scalar_baseline_oid", "scalar_target_oid"):
            ref = prefix + "/" + key
            if ref not in repo.references:
                if str(repo.references["refs/vcscore/materialized"].target) != descriptor["scalar_target_oid"]:
                    raise InvalidRepositoryStateError("Frozen scalar retention is missing before completion.")
            elif str(repo.references[ref].target) != descriptor[key]:
                raise InvalidRepositoryStateError("Frozen scalar retention ref changed its target.")
    except KeyError as exc:
        raise InvalidRepositoryStateError("Frozen materialization retention is missing.") from exc
    frozen.files()
    return frozen


def classify_physical(workspace: Path, frozen: FrozenWorkspaceInput) -> dict[str, str]:
    """Distinguish exact baseline/target paths; ambiguous physical progress refuses."""
    _validate_scalar_cursor(frozen.repo, frozen.descriptor)
    baseline, target = frozen.files()
    external = ExternalWorkspace(workspace)
    blockers = external.git_index_blockers()
    if blockers:
        raise InvalidRepositoryStateError(f"Refusing to materialize with dirty Git index paths: {blockers[0].path!r}.")
    states = {}
    pending = frozen.checkout()
    for path in sorted(set(baseline) | set(target) | set(pending)):
        destination = workspace / path
        for parent in destination.parents:
            if parent == workspace:
                break
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise InvalidRepositoryStateError(f"Refusing to materialize {path!r}: unsupported physical ancestor.")
        exact = external.read_exact_physical(path)
        if exact.is_unsupported:
            raise InvalidRepositoryStateError(
                f"Refusing to materialize {path!r}: physical path is an unsupported {exact.kind}."
            )
        old = baseline[path][:2] if path in baseline else None
        new = target[path][:2] if path in target else None
        if exact.file_tuple == new:
            states[path] = "target"
        elif path in pending:
            if not pending[path].matches(exact.file_tuple):
                raise InvalidRepositoryStateError(
                    f"Refusing to materialize {path!r}: local file changed after its reviewed checkout observation. "
                    "Preserve subsequent edits and restore the reviewed file before retrying."
                )
            states[path] = "baseline"
        elif exact.file_tuple == old:
            states[path] = "baseline"
        else:
            if old is None:
                raise InvalidRepositoryStateError(
                    f"Refusing to materialize {path!r}: physical file exists but materialized baseline is absent. "
                    "Preserve that file outside the project before retrying."
                )
            kind = "a local edit" if old == new else "conflicting local and selected changes"
            raise InvalidRepositoryStateError(
                f"Refusing to materialize {path!r}: physical file differs from materialized baseline and target "
                f"({kind}). Review the local change before retrying. Preserve your edits outside the project "
                "before restoring any original file and mode."
            )
    return states


def apply_workspace(workspace: Path, frozen: FrozenWorkspaceInput) -> None:
    """Replay remaining baseline paths using atomic content-and-mode replacement."""
    states = classify_physical(workspace, frozen)
    _, target = frozen.files()
    for change in frozen.changes():
        if states[change.path] == "target":
            continue
        destination = workspace / change.path
        if change.path not in target:
            destination.unlink()
            parent = destination.parent
            while parent != workspace:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
            continue
        content, mode, _oid = target[change.path]
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".vcscore-materializing-{uuid.uuid4().hex}")
        try:
            temporary.write_bytes(content)
            temporary.chmod(stat.S_IMODE(mode))
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def verify_workspace(workspace: Path, frozen: FrozenWorkspaceInput) -> None:
    """Verify the entire frozen workspace target before declaring completion."""
    if any(state != "target" for state in classify_physical(workspace, frozen).values()):
        raise InvalidRepositoryStateError(
            "Original workspace materialization target is physically incomplete. "
            "Review the outstanding changes before running `vcs-core recover-materialization --mode repair`."
        )


def complete_workspace(repo: pygit2.Repository, state: dict[str, object], workspace: Path) -> None:
    """Advance exactly the verified target, with idempotent original-predecessor checking."""
    frozen = restore_workspace_input(repo, state)
    verify_workspace(workspace, frozen)
    checkpoint = _string(state, "checkpoint_oid")
    create_or_update_reference(repo, WORKSPACE_CHECKPOINT_REF, pygit2.Oid(hex=checkpoint), force=True)


def verify_completed_workspace(repo: pygit2.Repository, state: dict[str, object], workspace: Path) -> bool:
    """Prove completion after partial artifact cleanup; never infer missing input before publication."""
    frozen = restore_workspace_input(repo, state)
    if str(repo.references[WORKSPACE_CHECKPOINT_REF].target) != _string(state, "checkpoint_oid") or str(
        repo.references["refs/vcscore/materialized"].target
    ) != _string(state, "scalar_target_oid"):
        return False
    verify_workspace(workspace, frozen)
    return True


def release_run_retention(repo_path: str, run_id: str) -> None:
    """Retire only this completed run's extra refs; the completed checkpoint retains bytes."""
    repo = pygit2.Repository(repo_path)
    read_checkpoint(repo)
    prefix = f"refs/vcscore/materialization-runs/{run_id}/"
    for ref in tuple(repo.references):
        if ref.startswith(prefix):
            repo.references[ref].delete()


def acknowledge_initial_adoption(store: Store, workspace: Path) -> None:
    """Record the existing init-adoption command's proven physical baseline."""
    from vcs_core.vcscore import VcsCore

    _, checkpoint = read_checkpoint(store._repo)
    identity = _mapping(checkpoint["identity"])
    selected = VcsCore(str(workspace), store=store)._selected_workspace_tree()
    frozen = plan_workspace_input(store, selected)
    if identity["source_kind"] != "initialized-baseline":
        # A retry may observe the exact checkpoint before or after the
        # independent scalar cursor update. Reverify all adopted files.
        if identity != frozen.identity or checkpoint["scalar_target_oid"] != frozen.descriptor["scalar_target_oid"]:
            raise InvalidRepositoryStateError("Initial adoption requires a fresh workspace completion checkpoint.")
        verify_workspace(workspace, frozen)
        return
    verify_workspace(workspace, frozen)
    _copy_tree(frozen.source_repo, frozen.repo, _string(frozen.identity, "tree_oid"))
    oid = _write_checkpoint(frozen.repo, frozen.descriptor, predecessor=frozen.baseline_oid)
    create_or_update_reference(frozen.repo, WORKSPACE_CHECKPOINT_REF, pygit2.Oid(hex=oid), force=True)
