# under-test: vcs_core._workspace_snapshot
"""Selected-source validation and its explicit initial scalar alternative."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from vcs_core import InvalidRepositoryStateError
from vcs_core._workspace_snapshot import render_workspace_snapshot, resolve_selected_workspace_tree
from vcs_core.testing import (
    DEFAULT_WORKSPACE_STORE_ID,
    SUBSTRATE_REVISION_METADATA_PATH,
    WorkspaceSubstrateAdapter,
    canonical_bytes,
    canonical_digest,
    compact_json_bytes,
    open_or_init_default_world_storage,
    workspace_state_revision_payload,
)

if TYPE_CHECKING:
    from vcs_core.store import Store


def _scalar_file(store: Store) -> None:
    child = store.fork(store.GROUND_REF, "scalar-initial")
    store._emit_effect(
        child,
        "FileCreate",
        {"path": "stale.txt"},
        workspace_changes=[("stale.txt", b"scalar bytes\n")],
        substrate="filesystem",
    )
    store.merge(child, store.GROUND_REF)


@pytest.mark.parametrize("tree_backed", [True, False])
def test_empty_selected_tree_and_explicit_digest_only_have_distinct_sources(store: Store, tree_backed: bool) -> None:
    _scalar_file(store)
    manager = open_or_init_default_world_storage(store.repo_path)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    adapter = WorkspaceSubstrateAdapter(manager)
    bundle = adapter.create_scan_candidate(
        operation_id="initial-source",
        payload=workspace_state_revision_payload((), byte_authority="tree-backed" if tree_backed else "digest-only"),
        parents=(),
        workspace_tree_oid=str(substrate.repo.TreeBuilder().write()) if tree_backed else None,
    )
    source = resolve_selected_workspace_tree(
        substrate,
        world_oid="source-world",
        binding="workspace",
        store_id=substrate.identity.store_id,
        resource_id=substrate.identity.resource_id,
        head=bundle.candidate.head,
    )
    assert (source is not None) is tree_backed
    snapshot = render_workspace_snapshot(store, store.GROUND_REF, selected_source=source)
    assert (snapshot.root / "stale.txt").exists() is not tree_backed
    if not tree_backed:
        assert (snapshot.root / "stale.txt").read_bytes() == b"scalar bytes\n"
    assert store.read_workspace_file(store.GROUND_REF, "stale.txt") == b"scalar bytes\n"


@pytest.mark.parametrize("identity_field", ["store_id", "resource_id"])
def test_selected_workspace_refuses_different_binding_identity(store: Store, identity_field: str) -> None:
    manager = open_or_init_default_world_storage(store.repo_path)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    identity = {"store_id": substrate.identity.store_id, "resource_id": substrate.identity.resource_id}
    identity[identity_field] = "different"
    with pytest.raises(InvalidRepositoryStateError, match="store identity"):
        resolve_selected_workspace_tree(
            substrate, world_oid="source-world", binding="workspace", head="0" * 40, **identity
        )


def test_selected_workspace_refuses_metadata_for_another_tree(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = open_or_init_default_world_storage(store.repo_path)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    bundle = WorkspaceSubstrateAdapter(manager).create_scan_candidate(
        operation_id="metadata-source",
        payload=workspace_state_revision_payload((), byte_authority="tree-backed"),
        parents=(),
        workspace_tree_oid=str(substrate.repo.TreeBuilder().write()),
    )
    metadata = substrate.read_revision_metadata(bundle.candidate.head)
    monkeypatch.setattr(substrate, "read_revision_metadata", lambda _head: replace(metadata, git_tree_oid="0" * 40))
    with pytest.raises(InvalidRepositoryStateError, match="revision metadata"):
        resolve_selected_workspace_tree(
            substrate,
            world_oid="source-world",
            binding="workspace",
            store_id=substrate.identity.store_id,
            resource_id=substrate.identity.resource_id,
            head=bundle.candidate.head,
        )


@pytest.mark.parametrize("embedded_tree", [True, False])
def test_digest_only_label_cannot_override_selected_tree_or_manifest(store: Store, embedded_tree: bool) -> None:
    _scalar_file(store)
    manager = open_or_init_default_world_storage(store.repo_path)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    bundle = WorkspaceSubstrateAdapter(manager).create_scan_candidate(
        operation_id="contradictory-source",
        payload=workspace_state_revision_payload((), byte_authority="tree-backed"),
        parents=(),
        workspace_tree_oid=str(substrate.repo.TreeBuilder().write()),
    )
    metadata = replace(
        substrate.read_revision_metadata(bundle.candidate.head), byte_authority="digest-only", git_tree_oid=None
    )
    commit = substrate.repo[bundle.candidate.head]
    payload = workspace_state_revision_payload((), byte_authority="digest-only")
    if embedded_tree:
        metadata = replace(metadata, payload_digest=canonical_digest(payload))
    meta = substrate.repo.TreeBuilder(commit.tree["meta"].id)
    meta.insert(
        SUBSTRATE_REVISION_METADATA_PATH.split("/")[-1],
        substrate.repo.create_blob(canonical_bytes(metadata.to_json())),
        0o100644,
    )
    tree = substrate.repo.TreeBuilder(commit.tree)
    tree.insert("meta", meta.write(), 0o040000)
    if embedded_tree:
        tree.insert("revision.json", substrate.repo.create_blob(compact_json_bytes(payload)), 0o100644)
    else:
        tree.remove("workspace")
    rewritten = str(
        substrate.repo.create_commit(
            None, commit.author, commit.committer, "invalid byte authority", tree.write(), commit.parent_ids
        )
    )
    # Reopen the store: this is an actual inconsistent commit, not a mocked
    # metadata return or cached source handle.
    fresh = open_or_init_default_world_storage(store.repo_path).store(DEFAULT_WORKSPACE_STORE_ID)
    assert fresh.read_revision_metadata(rewritten).byte_authority == "digest-only"
    with pytest.raises(InvalidRepositoryStateError, match="contradictory byte authority"):
        resolve_selected_workspace_tree(
            fresh,
            world_oid="source-world",
            binding="workspace",
            store_id=fresh.identity.store_id,
            resource_id=fresh.identity.resource_id,
            head=rewritten,
        )
