"""Own a prepared workspace tree until its exact publication is protected.

One Git ref in the workspace repository points to a commit whose tree is the
complete prepared output and whose message is its pending record. Write that
ref first and clear it last. A retry swaps commits with a single conditional
ref move, preserving the tree, logical operation and former envelope. The
JSON file is the readiness projection. After a stop it can be absent, or can
still match the immediately preceding commit during a retry. Other mismatches
are never auto-repaired.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._pygit2_helpers import require_commit, require_tree
from vcs_core._ref_txn import RefMove, run_update_ref_stdin
from vcs_core._workspace_authority import (
    WorkspaceAuthorityPending,
    _pending_path,
    read_pending_workspace_authority,
    write_pending_workspace_authority,
)
from vcs_core._workspace_snapshot import resolve_selected_workspace_tree
from vcs_core._world_refs import candidate_ref, encode_ref_component, operation_journal_ref, world_pin_ref
from vcs_core._world_storage_installation import DEFAULT_WORKSPACE_RESOURCE_ID, DEFAULT_WORKSPACE_STORE_ID
from vcs_core._world_substrate_adapters import WorkspaceSubstrateAdapter, WorkspaceSubstrateDriver
from vcs_core._world_types import compact_json_bytes
from vcs_core.git_store import create_commit_with_recovery, create_signature

if TYPE_CHECKING:
    from collections.abc import Iterator

    from vcs_core._workspace_snapshot import SelectedWorkspaceTree
    from vcs_core._world_storage_manager import WorldStorageManager
    from vcs_core._world_types import SubstrateHead

PIN_PREFIX = "refs/vcscore/workspace-authority/"
_HEADER = "vcscore/workspace-preparation/v1\n"


def pin_ref(operation_id: str) -> str:
    return PIN_PREFIX + encode_ref_component(operation_id)


@contextmanager
def workspace_writer(manager: WorldStorageManager, scalar: str) -> Iterator[None]:
    """Coordinated maintenance uses publication ownership. External Git requires quiescence."""
    with manager._publication_ownership.hold():
        for path in (scalar, manager.store(DEFAULT_WORKSPACE_STORE_ID).repo.path, manager.world_store.repo.path):
            for marker in ("gc.pid", "gc.pid.lock", "objects/maintenance.lock"):
                if (Path(path) / marker).exists():
                    raise InvalidRepositoryStateError(
                        "Git maintenance is active. Wait for it to finish before writing."
                    )
        try:
            yield
        except (KeyError, TypeError, ValueError, pygit2.GitError) as exc:
            raise InvalidRepositoryStateError(
                f"Cannot verify workspace authority. Preserve the store for inspection. {exc}"
            ) from exc


def resolve_workspace_head(
    manager: WorldStorageManager, world_oid: str, head: SubstrateHead
) -> SelectedWorkspaceTree | None:
    """Require the actual workspace driver identity, not just a readable OID."""
    expected = WorkspaceSubstrateAdapter(manager, driver=WorkspaceSubstrateDriver()).head(head.head)
    if head != expected:
        raise InvalidRepositoryStateError("Workspace binding disagrees with its configured store or resource.")
    return resolve_selected_workspace_tree(
        manager.store(head.store_id),
        world_oid=world_oid,
        binding=head.binding,
        store_id=head.store_id,
        resource_id=head.resource_id,
        head=head.head,
    )


def _local_database(repo: pygit2.Repository) -> pygit2.Odb:
    """Open only this repository's loose and packed objects, excluding all lenders."""
    objects = str(Path(repo.path) / "objects")
    db = pygit2.Odb()
    db.add_backend(pygit2.OdbBackendLoose(objects, -1, True), 1)
    db.add_backend(pygit2.OdbBackendPack(objects), 2)
    return db


def own_tree(repo: pygit2.Repository, tree_oid: str, *, import_missing: bool) -> None:
    """Copy each borrowed object once, then require exact local content on every replay.

    A ref in a borrower cannot protect a lender's objects from pruning. A private
    ODB write avoids libgit2's normal deduplication against alternates. In a
    prepared operation a missing descendant must never be silently re-imported.
    """
    db = _local_database(repo)
    seen: set[tuple[pygit2.Oid, str]] = set()

    def visit(oid: pygit2.Oid, kind: str) -> None:
        if (oid, kind) in seen:
            return
        seen.add((oid, kind))
        if import_missing and not db.exists(oid) and db.write(*repo.odb.read(oid)) != oid:
            raise InvalidRepositoryStateError(f"Borrowed workspace {kind} {oid} has the wrong digest.")
        obj_type, data = db.read(oid)
        expected_type = pygit2.GIT_OBJECT_TREE if kind == "tree" else pygit2.GIT_OBJECT_BLOB
        digest = hashlib.sha1(f"{kind} {len(data)}\0".encode(), usedforsecurity=False)
        digest.update(data)
        if obj_type != expected_type or digest.hexdigest() != str(oid):
            raise InvalidRepositoryStateError(f"Invalid workspace {kind} {oid}.")
        if kind == "tree":
            for entry in require_tree(repo, oid, context="prepared workspace"):
                if entry.filemode == pygit2.GIT_FILEMODE_TREE:
                    visit(entry.id, "tree")
                elif entry.filemode in (pygit2.GIT_FILEMODE_BLOB, pygit2.GIT_FILEMODE_BLOB_EXECUTABLE):
                    visit(entry.id, "blob")
                else:
                    raise InvalidRepositoryStateError(f"Unsupported workspace mode for {entry.name!r}.")

    visit(pygit2.Oid(hex=tree_oid), "tree")


def _validate_record(record: WorkspaceAuthorityPending) -> str:
    if (
        record.workspace_store_id != DEFAULT_WORKSPACE_STORE_ID
        or record.workspace_resource_id != DEFAULT_WORKSPACE_RESOURCE_ID
        or record.workspace_output_binding != "workspace"
        or record.phase != "scalar_committed"
        or record.workspace_tree_oid is None
        or record.scalar_source_commit is None
        or record.scope_world_id is None
    ):
        raise InvalidRepositoryStateError(f"Workspace authority identity is invalid for {record.operation_id!r}.")
    return record.workspace_tree_oid


def _message(record: WorkspaceAuthorityPending) -> str:
    return _HEADER + compact_json_bytes(record.to_dict()).decode("ascii")


def _decode(repo: pygit2.Repository, oid: pygit2.Oid, ref: str) -> WorkspaceAuthorityPending:
    commit = require_commit(repo, oid, context="workspace preparation")
    if not commit.message.startswith(_HEADER):
        raise InvalidRepositoryStateError(f"Unexplained workspace protection {ref!r}. Preserve it for inspection.")
    record = WorkspaceAuthorityPending.from_dict(json.loads(commit.message[len(_HEADER) :]))
    if (
        _message(record) != commit.message
        or ref != pin_ref(record.operation_id)
        or _validate_record(record) != str(commit.tree_id)
        or len(commit.parent_ids) != int(record.retry_count > 0)
    ):
        raise InvalidRepositoryStateError(f"Invalid workspace protection {ref!r}. Preserve it for inspection.")
    return record


def _target(repo: pygit2.Repository, ref: str) -> pygit2.Oid:
    if ref in repo.references:
        target = repo.references[ref].target
        if isinstance(target, pygit2.Oid):
            return target
    raise InvalidRepositoryStateError(f"Missing or indirect workspace protection {ref!r}. Preserve the store.")


def require_pin(repo: pygit2.Repository, record: WorkspaceAuthorityPending) -> pygit2.Oid:
    tree_oid = _validate_record(record)
    ref = pin_ref(record.operation_id)
    target = _target(repo, ref)
    if _decode(repo, target, ref) != record:
        raise InvalidRepositoryStateError(f"Workspace protection disagrees with operation {record.operation_id!r}.")
    own_tree(repo, tree_oid, import_missing=False)
    return target


def _move(repo: pygit2.Repository, move: RefMove) -> None:
    result = run_update_ref_stdin(repo, (move,))
    if not result.ok:
        raise InvalidRepositoryStateError(f"Cannot update workspace protection {move.ref!r}: {result.detail}")


def _is_successor(record: WorkspaceAuthorityPending, previous: WorkspaceAuthorityPending) -> bool:
    return record == replace(
        previous, updated_at_unix_ns=record.updated_at_unix_ns, retry_count=previous.retry_count + 1
    )


def protect(
    repo: pygit2.Repository, record: WorkspaceAuthorityPending, *, previous: WorkspaceAuthorityPending | None = None
) -> None:
    tree_oid = _validate_record(record)
    old = None
    if previous is None:
        own_tree(repo, tree_oid, import_missing=True)
    else:
        if not _is_successor(record, previous):
            raise InvalidRepositoryStateError("Workspace retry changed the preparation identity.")
        old = require_pin(repo, previous)
    sig = create_signature("workspace-authority")
    oid = create_commit_with_recovery(
        repo, None, sig, sig, _message(record), pygit2.Oid(hex=tree_oid), [] if old is None else [old]
    )
    ref = pin_ref(record.operation_id)
    if _decode(repo, oid, ref) != record:
        raise InvalidRepositoryStateError("Cannot verify workspace protection before handoff.")
    _move(repo, RefMove(ref, str(oid), None if old is None else str(old)))


def release(repo: pygit2.Repository, record: WorkspaceAuthorityPending, expected: pygit2.Oid) -> None:
    _move(repo, RefMove(pin_ref(record.operation_id), None, str(expected)))


def reconcile(repo: pygit2.Repository, scalar: str) -> None:
    """Repair only missing or exact predecessor projections. Never discard an unexplained ref."""
    for ref in repo.references:
        if not ref.startswith(PIN_PREFIX):
            continue
        oid = _target(repo, ref)
        try:
            record = _decode(repo, oid, ref)
        except (KeyError, TypeError, ValueError, pygit2.GitError) as exc:
            raise InvalidRepositoryStateError(
                f"Cannot verify workspace protection {ref!r}. Preserve it for inspection."
            ) from exc
        if _pending_path(scalar, record.operation_id).exists():
            prior = read_pending_workspace_authority(scalar, record.operation_id)
            if prior == record:
                continue
            pin = require_commit(repo, oid, context="workspace preparation")
            if not pin.parent_ids or _decode(repo, pin.parent_ids[0], ref) != prior or not _is_successor(record, prior):
                raise InvalidRepositoryStateError(
                    f"Workspace protection disagrees with operation {record.operation_id!r}. Preserve it for inspection."
                )
        require_pin(repo, record)
        write_pending_workspace_authority(scalar, record)


def attempt_candidate(manager: WorldStorageManager, record: WorkspaceAuthorityPending) -> str | None:
    """A collided or redirected candidate is not evidence for this attempt."""
    store = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    op = record.publication_operation_id
    ref = candidate_ref(op, record.workspace_output_binding)
    if ref not in store.repo.references:
        if any(
            operation_journal_ref(family, op) in manager.world_store.repo.references
            for family in ("open", "closed", "archived")
        ):
            raise InvalidRepositoryStateError(f"Missing candidate for journaled workspace attempt {op!r}.")
        return None
    target = str(_target(store.repo, ref))
    provenance = store.validate_prepared_candidate(target, evidence_resolver=manager.world_store.resolve_evidence_ref)
    parents: tuple[str, ...] = ()
    if record.expected_input_world_oid is not None:
        world = manager.read_world(record.expected_input_world_oid)
        previous = world.snapshot.by_binding().get(record.workspace_output_binding)
        if previous is not None:
            parents = (previous.head,)
    if (
        provenance.metadata.produced_by_operation_id != op
        or provenance.metadata.git_tree_oid != _validate_record(record)
        or provenance.preparation.binding != record.workspace_output_binding
        or provenance.parent_heads != parents
    ):
        raise InvalidRepositoryStateError(f"Candidate disagrees with workspace attempt {op!r}.")
    return target


def require_published(manager: WorldStorageManager, record: WorkspaceAuthorityPending, world_oid: str | None) -> None:
    """Prove exact parent, operation, selected tree and retention before releasing the pending pin."""
    if world_oid is None or str(_target(manager.world_store.repo, record.scope_ref)) != world_oid:
        raise InvalidRepositoryStateError("Workspace authority ref changed before handoff.")
    world = manager.read_world(world_oid)
    parents = () if record.expected_input_world_oid is None else (record.expected_input_world_oid,)
    if world.parent_oids != parents or world.transition.get("operation_id") != record.publication_operation_id:
        raise InvalidRepositoryStateError("Workspace publication operation or input changed.")
    head = world.snapshot.head_for(record.workspace_output_binding)
    selected = resolve_workspace_head(manager, world_oid, head)
    if selected is None or selected.tree_oid != _validate_record(record):
        raise InvalidRepositoryStateError("Published workspace tree disagrees with the prepared operation.")
    retained = world_pin_ref(manager.world_store.world_store_id, world_oid, head.binding)
    if str(_target(selected.repo, retained)) != head.head:
        raise InvalidRepositoryStateError("Published workspace head is not protected.")
