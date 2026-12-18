"""Frozen workspace inputs, retained completion checkpoints and safe physical replay.

These are filesystem materializer capabilities, not another materialization coordinator.
Selected state supplies the desired input. A separate checkpoint records verified physical
completion; prepared checkpoints remain retained by the existing run ledger's retention refs.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pygit2

from vcs_core import _physical_files as physical
from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._materialization_run import materialization_run_directory
from vcs_core._pygit2_helpers import require_blob, require_commit, require_tree
from vcs_core._workspace_checkout import CheckoutRequirement, pending_checkout
from vcs_core._workspace_external import ExternalWorkspace, validate_relative_path
from vcs_core._workspace_staging import FileAttempt, Staging, UncertainFileAttemptError
from vcs_core.git_store import (
    build_dual_tree,
    build_effect_meta_tree,
    create_commit_with_recovery,
    create_or_update_reference,
    create_signature,
    read_effect_json,
)
from vcs_core.types import FileChange, posix_to_git_mode

if TYPE_CHECKING:
    from vcs_core._workspace_snapshot import SelectedWorkspaceTree
    from vcs_core.store import Store

WORKSPACE_CHECKPOINT_REF = "refs/vcscore/materialized-workspace"
_SCHEMA = 2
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
    identity: dict[str, object] = {
        "source_kind": "initialized-baseline",
        "binding": "workspace",
        "store_id": "coordination",
        "resource_id": "fs:repo-main",
        "head": scalar_oid,
        "tree_oid": tree_oid,
        "world_oid": None,
        "attachment_id": None,
        "physical_modes": {},
        "verified_absent": {},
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
    identity = _mapping(metadata["identity"])
    files = read_tree_files(repo, _string(identity, "tree_oid"))
    _physical_modes(identity, files)
    if set(files) & _mapping(identity["verified_absent"]).keys():
        raise InvalidRepositoryStateError("Workspace completion records contradictory absence.")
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
        _mapping(identity.get("physical_modes"))
        _mapping(identity.get("verified_absent"))
        if "attachment_id" not in identity or (
            identity["attachment_id"] is not None and not isinstance(identity["attachment_id"], str)
        ):
            raise InvalidRepositoryStateError("Workspace checkpoint has no valid attachment identity.")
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
    run_id: str | None = None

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
            if requirement.attachment_id == self.identity["attachment_id"]:
                pending[path] = requirement
        return pending

    def staging(self) -> Staging:
        directory = materialization_run_directory(self.repo.path, self.run_id) if self.run_id is not None else None
        return Staging(directory, self.unit_id, required=directory is not None)

    def prepare_attempts(self, directory: Path, workspace: Path) -> None:
        """Seed every mutable path before granting any file effect authority."""
        staging = self.staging()
        if staging.directory != directory:
            raise InvalidRepositoryStateError("Workspace attempt directory does not match the original run.")
        _, target = self.files()
        modes = _physical_modes(self.identity, target)
        if self.identity.get("restore"):
            _restore_inventory(workspace, set())
            paths = set(target)
        else:
            paths = set(self.checkout()) | {change.path for change in self.changes()}
        for path in sorted(paths):
            before = physical.observe(workspace, path)
            new = target[path][:2] if path in target else None
            matched = not before.is_unsupported and before.file_tuple == new and before.permissions == modes.get(path)
            staging.persist(
                FileAttempt(self.unit_id, path, "complete" if matched else "prepared", None, before.identity)
            )

    def owned_staging(self, workspace: Path) -> frozenset[Path]:
        if self.run_id is None:
            return frozenset()
        staging = self.staging()
        _, target = self.files()
        modes = _physical_modes(self.identity, target)
        owned = set()
        for change in self.changes():
            path = change.path
            exact = physical.observe(workspace, path)
            new = target[path][:2] if path in target else None
            staged = staging.check(
                workspace,
                path,
                observed=exact,
                matched=not exact.is_unsupported and exact.file_tuple == new and exact.permissions == modes.get(path),
                data=new[0] if new is not None else None,
                mode=modes.get(path),
            )
            if staged is not None:
                owned.add(staged)
        return frozenset(owned)

    def target_modes(self) -> dict[str, int]:
        return _physical_modes(self.identity, self.files()[1])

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


def _physical_modes(identity: dict[str, object], files: dict[str, FileState]) -> dict[str, int]:
    raw = _mapping(identity.get("physical_modes"))
    if raw.keys() != files.keys():
        raise InvalidRepositoryStateError("Workspace permission inventory differs from the selected files.")
    result: dict[str, int] = {}
    for path, mode in raw.items():
        if type(mode) is not int or mode not in physical.PERMISSIONS or posix_to_git_mode(mode) != files[path][1]:
            raise InvalidRepositoryStateError(f"Invalid saved physical permissions for {path!r}.")
        result[path] = mode
    return result


def _planned_modes(
    previous: dict[str, object],
    new: dict[str, object],
    target: dict[str, FileState],
    adoption: dict[str, int] | None,
    lineage: tuple[str, ...],
    mask: int | None,
) -> dict[str, int]:
    original = _mapping(previous["physical_modes"])
    captures = _mapping(new.get("checkout", {}))
    modes: dict[str, int] = {}
    for path, value in captures.items():
        capture = CheckoutRequirement.parse(value)
        if capture.path != path:
            raise InvalidRepositoryStateError("Checkout requirement names a different path.")
        capture.verify_attachment(cast("str | None", new["attachment_id"]), lineage)
    for path, (_, logical, _) in target.items():
        mode = original.get(path)
        if adoption is not None:
            mode = adoption.get(path)
            if mode is None:
                raise InvalidRepositoryStateError(f"Adoption source missing file {path!r}.")
        elif path in captures:
            captured = CheckoutRequirement.parse(captures[path]).permissions
            if mode is not None and mode != captured:
                raise InvalidRepositoryStateError(f"Local capture would change saved permissions at {path!r}.")
            mode = captured
        if mode is None:
            if mask is None:
                mask = physical.creation_mask()
            mode = stat.S_IMODE(logical) & ~mask
        elif isinstance(mode, int) and posix_to_git_mode(mode) != logical:
            # A logical executable change retains the file's private/ordinary class.
            mode = stat.S_IMODE(logical) & (0o700 if mode in (0o600, 0o700) else 0o755)
        if type(mode) is not int:
            raise InvalidRepositoryStateError(f"Invalid source permissions at {path!r}.")
        try:
            modes[path] = physical.check_permissions(path, mode)
        except ValueError as exc:
            raise InvalidRepositoryStateError(str(exc)) from exc
    return modes


def plan_workspace_input(
    store: Store,
    selected: SelectedWorkspaceTree | None,
    *,
    workspace: Path | None = None,
    adoption: bool = False,
    restore_attachment_id: str | None = None,
    restore_mask: int | None = None,
) -> FrozenWorkspaceInput:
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
    if selected is not None and (
        pending := pending_checkout(selected.world_oid, previous.get("world_oid"), selected.read_world)
    ):
        identity["checkout"] = pending
    original_attachment = getattr(store, "_attachment_id", None)
    identity["attachment_id"] = restore_attachment_id or original_attachment
    lineage = tuple(getattr(store, "_attachment_lineage", ()))
    if original_attachment is not None:
        lineage += (original_attachment,)
    if previous.get("attachment_id") not in (*lineage, None) and previous["source_kind"] != "initialized-baseline":
        raise InvalidRepositoryStateError("Unverified workspace completion attachment.")
    target = read_tree_files(source_repo, _string(identity, "tree_oid"))
    adopted_modes: dict[str, int] | None = None
    absent = _mapping(previous["verified_absent"]).copy()
    removed = set(_mapping(previous["physical_modes"])) - set(target)
    if restore_attachment_id is not None:
        identity["restore"] = True
        absent = {}
    elif workspace is not None and (adoption or removed):
        external = ExternalWorkspace(workspace)
        tracked = external.tracked_files()
        if adoption:
            adopted_modes = {}
            for path in target:
                observed = external.read_exact_physical(path)
                if observed.permissions is None:
                    raise InvalidRepositoryStateError(f"Missing permissions for adopted file {path!r}.")
                adopted_modes[path] = observed.permissions
            removed.update(set(tracked) - set(target))
        for path in removed:
            if path in tracked:
                absent[path] = tracked[path]
    identity["verified_absent"] = {path: value for path, value in absent.items() if path not in target}
    identity["physical_modes"] = _planned_modes(previous, identity, target, adopted_modes, lineage, restore_mask)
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
    frozen = FrozenWorkspaceInput(
        repo, repo, baseline_oid, descriptor, _string(state, "retention_prefix").split("/")[-1]
    )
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


def checkpoint_published(repo: pygit2.Repository, state: dict[str, object]) -> bool:
    """Validate the exact retained input before trusting a published checkpoint."""
    restore_workspace_input(repo, state)
    return str(repo.references[WORKSPACE_CHECKPOINT_REF].target) == _string(state, "checkpoint_oid")


def classify_physical(
    workspace: Path,
    frozen: FrozenWorkspaceInput,
    *,
    observed: dict[str, physical.ExactPhysicalState] | None = None,
    issues: dict[str, str] | None = None,
    published: bool = False,
) -> dict[str, str]:
    """Distinguish exact baseline/target paths; ambiguous physical progress refuses."""
    _validate_scalar_cursor(frozen.repo, frozen.descriptor)
    baseline, target = frozen.files()
    external = ExternalWorkspace(workspace)
    blockers = external.git_index_blockers()
    if blockers:
        message = (
            f"Refusing to materialize with dirty Git index paths: {blockers[0].path!r} "
            f"({blockers[0].reason}). Resolve the index entry before retrying."
        )
        if issues is None:
            raise InvalidRepositoryStateError(message)
        issues[""] = message
    states: dict[str, str] = {}
    pending = frozen.checkout()
    _, checkpoint = read_checkpoint(frozen.repo, frozen.baseline_oid)
    original_modes = _physical_modes(_mapping(checkpoint["identity"]), baseline)
    modes = _physical_modes(frozen.identity, target)
    paths = set(baseline) | set(target) | set(pending)
    staging = frozen.staging()
    try:
        physical.validate_names(workspace, sorted(paths))
    except (OSError, ValueError) as exc:
        raise InvalidRepositoryStateError(f"Cannot represent checkout names: {exc}") from exc

    def classify_path(path: str) -> None:
        exact = external.read_exact_physical(path)
        if observed is not None:
            observed[path] = exact
        if exact.is_unsupported:
            raise InvalidRepositoryStateError(
                f"Refusing to materialize {path!r}: physical path is an unsupported {exact.kind}. {exact.detail or ''}"
            )
        old = baseline[path][:2] if path in baseline else None
        new = target[path][:2] if path in target else None
        matched = exact.file_tuple == new and exact.permissions == modes.get(path)
        if published and issues is not None:
            if not matched:
                issues[path] = f"Checkout drift at {path!r} after verified file completion. Preserve the later edit."
            states[path] = "completed"
            return
        if matched:
            states[path] = "target"
        elif path in pending:
            if not pending[path].matches(exact.file_tuple) or pending[path].permissions != exact.permissions:
                raise InvalidRepositoryStateError(
                    f"Refusing to materialize {path!r}: local file changed after its reviewed checkout observation. "
                    "Preserve subsequent edits and restore the reviewed file before retrying."
                )
            states[path] = "baseline"
        elif exact.file_tuple == old and exact.permissions == original_modes.get(path):
            states[path] = "baseline"
        elif exact.file_tuple in (old, new) and exact.permissions is not None:
            raise InvalidRepositoryStateError(
                f"Refusing to materialize {path!r}: permissions {exact.permissions:04o} differ from the saved mode. "
                "Preserve your changes and verify the file permissions before retrying."
            )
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
        if path in pending or old != new:
            staging.check(
                workspace,
                path,
                observed=exact,
                matched=matched,
                data=new[0] if new is not None else None,
                mode=modes.get(path),
            )

    for path in sorted(paths):
        try:
            classify_path(path)
        except InvalidRepositoryStateError as exc:
            if issues is None:
                raise
            states[path] = "unknown" if isinstance(exc, UncertainFileAttemptError) else "blocked"
            issues[path] = str(exc)
    return states


def apply_workspace(workspace: Path, frozen: FrozenWorkspaceInput, *, run_directory: Path | None = None) -> None:
    """Replay remaining baseline paths using atomic content-and-mode replacement."""
    if frozen.identity.get("restore") is True:
        raise InvalidRepositoryStateError("Restore requires a verified exclusive destination and render grant.")
    observed: dict[str, physical.ExactPhysicalState] = {}
    states = classify_physical(workspace, frozen, observed=observed)
    _, target = frozen.files()
    modes = _physical_modes(frozen.identity, target)
    staging = frozen.staging()
    if run_directory is not None and run_directory != staging.directory:
        raise InvalidRepositoryStateError("Frozen workspace run directory disagrees with its operation.")
    for change in frozen.changes():
        if states[change.path] == "target":
            continue
        value = target.get(change.path)
        staging.write(workspace, observed[change.path], value[0] if value is not None else None, modes.get(change.path))


def verify_workspace(workspace: Path, frozen: FrozenWorkspaceInput) -> None:
    """Verify the entire frozen workspace target before declaring completion."""
    if frozen.identity.get("restore") is True:
        verify_restore(workspace, frozen)
        return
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
    del workspace
    restore_workspace_input(repo, state)
    return str(repo.references[WORKSPACE_CHECKPOINT_REF].target) == _string(state, "checkpoint_oid") and str(
        repo.references["refs/vcscore/materialized"].target
    ) == _string(state, "scalar_target_oid")


def release_run_retention(repo_path: str, run_id: str) -> None:
    """Retire only this completed run's extra refs; the completed checkpoint retains bytes."""
    repo = pygit2.Repository(repo_path)
    read_checkpoint(repo)
    prefix = f"refs/vcscore/materialization-runs/{run_id}/"
    for ref in tuple(repo.references):
        if ref in {prefix + "workspace", prefix + "scalar_baseline_oid", prefix + "scalar_target_oid"}:
            repo.references[ref].delete()


def acknowledge_initial_adoption(store: Store, workspace: Path) -> None:
    """Record the existing init-adoption command's proven physical baseline."""
    from vcs_core.vcscore import VcsCore

    _, checkpoint = read_checkpoint(store._repo)
    identity = _mapping(checkpoint["identity"])
    selected = VcsCore(str(workspace), store=store)._selected_workspace_tree()
    frozen = plan_workspace_input(store, selected, workspace=workspace, adoption=True)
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


def preflight_restore(destination: Path, frozen: FrozenWorkspaceInput) -> None:
    """Check destination capabilities before the restore owner reserves a name."""
    if frozen.identity.get("restore") is not True or not frozen.identity.get("attachment_id"):
        raise InvalidRepositoryStateError("A restore needs frozen successor attachment evidence.")
    _validate_scalar_cursor(frozen.repo, frozen.descriptor)
    targets = frozen.target_modes()
    try:
        root = destination.parent
        name_limit = os.pathconf(root, "PC_NAME_MAX")
        path_limit = os.pathconf(root, "PC_PATH_MAX")
        physical.validate_names(root, (destination.name + "/" + path for path in sorted(targets)))
        staging = root / (".vcs-core-restore-restore-" + "0" * 32)
        # Git and the control plane use absolute names for directory discovery
        # and readback. File replacement itself uses a short relative sibling.
        candidates = [
            *(destination / target for target in targets),
            destination / ".git/vcs-core/projects" / ("0" * 64),
            destination / ".git/vcs-core/pending-restore",
            staging / ".git/vcs-core/pending-restore",
        ]
        for candidate in candidates:
            relative = candidate.relative_to(root)
            if name_limit > 0 and any(len(os.fsencode(part)) > name_limit for part in relative.parts):
                raise ValueError(f"{relative!s} exceeds the {name_limit}-byte component limit")
            if path_limit > 0 and len(os.fsencode(candidate)) >= path_limit:
                raise ValueError(f"{relative!s} exceeds the {path_limit}-byte path limit at this destination")
    except (OSError, ValueError) as exc:
        raise InvalidRepositoryStateError(f"Cannot represent the full restore at {destination}. {exc}") from exc


def _restore_inventory(destination: Path, expected: set[str]) -> None:
    """Reject additional occupants, including empty directories and ignored names."""
    dirs = {parent.as_posix() for name in expected for parent in Path(name).parents if parent.parts}

    def walk(parent: int, prefix: str) -> None:
        for name in os.listdir(parent):
            path = prefix + name
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if path == ".git" and stat.S_ISDIR(info.st_mode):
                continue
            if path in dirs and stat.S_ISDIR(info.st_mode):
                child = os.open(name, physical.DIRECTORY, dir_fd=parent)
                try:
                    walk(child, path + "/")
                finally:
                    os.close(child)
            elif path not in expected or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise InvalidRepositoryStateError(f"Unexpected restore occupant {path!r}. Preserve it before retrying.")

    root = os.open(destination, physical.DIRECTORY)
    try:
        walk(root, "")
    finally:
        os.close(root)


def _restore_assessment(destination: Path, frozen: FrozenWorkspaceInput) -> dict[str, physical.ExactPhysicalState]:
    preflight_restore(destination, frozen)
    external = ExternalWorkspace(destination)
    if external.git_workspace is None or external.git_workspace.root != destination.resolve():
        raise InvalidRepositoryStateError("Missing fresh Git worktree at the restore destination.")
    if not pygit2.Repository(str(destination)).head_is_unborn or external.git_index_blockers():
        raise InvalidRepositoryStateError(
            "Restore requires an unborn HEAD and empty Git index. Preserve any Git edits."
        )
    _, target = frozen.files()
    modes = _physical_modes(frozen.identity, target)
    missing: dict[str, physical.ExactPhysicalState] = {}
    staging = frozen.staging()
    expected = set(target)
    for path, (data, logical, _) in target.items():
        exact = external.read_exact_physical(path)
        matched = exact.file_tuple == (data, logical) and exact.permissions == modes[path]
        if not matched and exact.kind != "absent":
            raise InvalidRepositoryStateError(
                f"Unexpected restore file or permissions at {path!r}. Preserve later work before retrying."
            )
        attempt = staging.read(path)
        if matched and (
            attempt is None
            or attempt.phase not in {"ready", "complete"}
            or exact.identity is None
            or exact.identity[:2] != attempt.staging
        ):
            raise InvalidRepositoryStateError(f"Cannot prove this restore wrote {path!r}. Preserve the occupant.")
        temporary = staging.check(destination, path, observed=exact, matched=matched, data=data, mode=modes[path])
        if temporary is not None:
            expected.add(temporary.relative_to(destination).as_posix())
        if not matched:
            missing[path] = exact
    _restore_inventory(destination, expected)
    return missing


def render_restore(destination: Path, frozen: FrozenWorkspaceInput, *, run_directory: Path) -> None:
    """Render the whole selection after the caller's durable exclusive grant."""
    staging = frozen.staging()
    if run_directory != staging.directory:
        raise InvalidRepositoryStateError("Restore staging must belong to the original frozen operation.")
    missing = _restore_assessment(destination, frozen)
    if missing and read_checkpoint_identity(frozen.repo)[0] != frozen.baseline_oid:
        raise InvalidRepositoryStateError("Restore completion ended file-writing authority.")
    _, target = frozen.files()
    modes = _physical_modes(frozen.identity, target)
    for path in sorted(missing):
        staging.write(destination, missing[path], target[path][0], modes[path])
    verify_restore(destination, frozen)


def verify_restore(destination: Path, frozen: FrozenWorkspaceInput) -> None:
    """Verify the exact restored tree without inferring completion from the delta."""
    missing = _restore_assessment(destination, frozen)
    if missing:
        raise InvalidRepositoryStateError(f"Restore is incomplete. Missing {next(iter(missing))!r}.")
