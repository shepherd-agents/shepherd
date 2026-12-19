# under-test: vcs_core._workspace_snapshot
"""Selected-source validation and its explicit initial scalar alternative."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from vcs_core import InvalidRepositoryStateError, VcsCore
from vcs_core._workspace_snapshot import render_workspace_snapshot, resolve_selected_workspace_tree
from vcs_core.runtime_api import initialize_project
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


def _managed(tmp_path: Path) -> Store:
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "-C", str(project), "init", "-q", "--template="], check=True)
    (project / "asset").write_bytes(b"a" * 3 * 1024 * 1024)
    initialize_project(project, adoption="worktree")
    return VcsCore(str(project))._store


def test_managed_cache_bounds_idle_bytes_and_keeps_immutable_history(tmp_path: Path) -> None:
    store = _managed(tmp_path)
    first = render_workspace_snapshot(store, store.GROUND_REF)
    history = store.MAT_REF
    assert first.pin
    _scalar_file(store)
    second = render_workspace_snapshot(store, store.GROUND_REF)
    cache = second.root.parent.parent
    assert second.pin
    assert first.root.exists()
    assert first.tree_oid != second.tree_oid
    first.pin.close()
    # Unresolved physical work may still depend on the old tree.
    dirty = Path(store.repo_path) / "dirty"
    dirty.touch()
    render_workspace_snapshot(store, store.GROUND_REF)
    assert first.root.exists()
    dirty.unlink()
    for _ in range(3):
        render_workspace_snapshot(store, store.GROUND_REF)
    assert list(cache.iterdir()) == [second.root.parent]
    assert sum(path.stat().st_size for path in cache.rglob("asset")) == 3 * 1024 * 1024
    assert store.read_workspace_file(history, "asset") == b"a" * 3 * 1024 * 1024
    assert store.read_workspace_file(history, "stale.txt") is None
    second.pin.close()
    shutil.rmtree(cache)
    rebuilt = render_workspace_snapshot(store, store.GROUND_REF)
    assert rebuilt.tree_oid == second.tree_oid
    assert (rebuilt.root / "stale.txt").read_bytes() == b"scalar bytes\n"


def test_only_proven_released_temporary_is_reclaimed(tmp_path: Path) -> None:
    store = _managed(tmp_path)
    first = render_workspace_snapshot(store, store.GROUND_REF)
    assert first.pin
    cache = first.root.parent.parent
    temp = cache / f".tmp-{first.tree_oid}-{'a' * 32}"
    first.root.parent.rename(temp)
    foreign = cache / f".tmp-{first.tree_oid}-{'b' * 32}"
    shutil.copytree(temp, foreign)
    _scalar_file(store)
    render_workspace_snapshot(store, store.GROUND_REF)
    assert temp.is_dir()
    assert foreign.is_dir()
    first.pin.close()
    render_workspace_snapshot(store, store.GROUND_REF)
    assert not temp.exists()
    assert (foreign / "root/asset").is_file()
    foreign.rename(first.root.parent)
    with pytest.raises(InvalidRepositoryStateError, match="Unverified workspace render"):
        render_workspace_snapshot(store, store.MAT_REF)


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
