# under-test: vcs_core._substrate_tree_read
"""Tranche 3 tests: materialization reads from the substrate workspace tree.

Tree-backed substrate revisions embed the workspace bytes as a Git tree at
``workspace/``. After Tranche 2 wired the capture/scan/adopt/overlay paths to
produce tree-backed revisions, Tranche 3 has the filesystem substrate prefer
that tree as the byte source. Materialization now resolves and validates the
whole selected input before retaining a versioned original target. Missing
selected objects refuse in every mode; only supported initial inputs use scalar.

These tests cover:

- the low-level reader (``read_substrate_workspace_file``);
- the VcsCore byte-source method picking tree-backed when the ground world's
  workspace head is tree-backed;
- the scalar fallback for digest-only revisions and pre-v2 installs;
- end-to-end materialization succeeds when scalar bytes are unavailable but
  the substrate tree is, proving the materializer's dependency on scalar
  GROUND_REF is compensable.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pygit2
import pytest
from vcs_core._substrate_tree_read import read_substrate_workspace_file
from vcs_core._world_storage_installation import (
    DEFAULT_WORKSPACE_STORE_ID,
    open_or_init_default_world_storage,
)
from vcs_core._world_substrate_adapters import (
    WorkspaceSubstrateAdapter,
    workspace_state_revision_payload,
)
from vcs_core.store import Store
from vcs_core.vcscore import VcsCore


def _digest(content: bytes) -> str:
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


# --- read_substrate_workspace_file ---


def test_read_substrate_workspace_file_returns_bytes_and_mode(tmp_path) -> None:
    repo_path = tmp_path / ".vcscore"
    Store(str(repo_path))
    manager = open_or_init_default_world_storage(repo_path)
    workspace = WorkspaceSubstrateAdapter(manager)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    # Author a tree in the substrate (no alternates needed for this path).
    builder = substrate.repo.TreeBuilder()
    blob_oid = substrate.repo.create_blob(b"alpha\n")
    builder.insert("a.txt", blob_oid, pygit2.GIT_FILEMODE_BLOB)
    tree_oid = str(builder.write())
    payload = workspace_state_revision_payload(
        ({"path": "a.txt", "state": "present", "mode": 0o100644, "content_digest": _digest(b"alpha\n")},),
        byte_authority="tree-backed",
    )
    bundle = workspace.create_scan_candidate(
        operation_id="op-tree", payload=payload, parents=(), workspace_tree_oid=tree_oid
    )

    result = read_substrate_workspace_file(substrate.repo, bundle.candidate.head, "a.txt")
    assert result is not None
    content, mode = result
    assert content == b"alpha\n"
    assert mode == pygit2.GIT_FILEMODE_BLOB


def test_read_substrate_workspace_file_returns_none_when_workspace_tree_unreachable(
    tmp_path,
) -> None:
    """If the substrate cannot resolve the ``workspace/`` tree (e.g. alternates
    removed), the reader must return ``None``, not raise ``KeyError``.

    The substrate revision's root tree always lives in the substrate's own ODB,
    but the embedded ``workspace/`` subtree may live in the scalar coord store
    and be reached only through ``objects/info/alternates``. Pulling the
    alternates link out must degrade to a clean None so the materializer's
    scalar fallback kicks in cleanly.
    """
    repo_path = tmp_path / ".vcscore"
    store = Store(str(repo_path))
    manager = open_or_init_default_world_storage(repo_path)
    workspace = WorkspaceSubstrateAdapter(manager)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    # Author the workspace tree in the SCALAR coord store — the substrate's
    # alternates points at ``repo_path``, so the tree is visible to substrate
    # only through alternates.
    scalar_repo = store._repo
    scalar_blob = scalar_repo.create_blob(b"alpha\n")
    scalar_builder = scalar_repo.TreeBuilder()
    scalar_builder.insert("a.txt", scalar_blob, pygit2.GIT_FILEMODE_BLOB)
    scalar_tree_oid = str(scalar_builder.write())
    payload = workspace_state_revision_payload(
        ({"path": "a.txt", "state": "present", "mode": 0o100644, "content_digest": _digest(b"alpha\n")},),
        byte_authority="tree-backed",
    )
    bundle = workspace.create_scan_candidate(
        operation_id="op-alt", payload=payload, parents=(), workspace_tree_oid=scalar_tree_oid
    )
    # Sanity check: alternates makes the read work.
    served = read_substrate_workspace_file(substrate.repo, bundle.candidate.head, "a.txt")
    assert served == (b"alpha\n", pygit2.GIT_FILEMODE_BLOB)

    # Now sever the alternates link and open a FRESH pygit2 handle on the
    # substrate so libgit2 does not retain a cached alternates view.
    alternates_path = Path(substrate.repo.path) / "objects" / "info" / "alternates"
    assert alternates_path.exists()
    alternates_path.unlink()
    fresh_repo = pygit2.Repository(substrate.repo.path)

    # The workspace tree is no longer reachable from the substrate. The reader
    # must return None gracefully rather than letting a KeyError escape.
    assert read_substrate_workspace_file(fresh_repo, bundle.candidate.head, "a.txt") is None


def test_read_substrate_workspace_file_returns_none_for_digest_only_revision(tmp_path) -> None:
    repo_path = tmp_path / ".vcscore"
    Store(str(repo_path))
    manager = open_or_init_default_world_storage(repo_path)
    workspace = WorkspaceSubstrateAdapter(manager)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    payload = workspace_state_revision_payload(
        ({"path": "a.txt", "state": "present", "mode": 0o100644, "content_digest": _digest(b"a")},)
    )
    bundle = workspace.create_scan_candidate(operation_id="op-digest", payload=payload, parents=())

    assert read_substrate_workspace_file(substrate.repo, bundle.candidate.head, "a.txt") is None


def test_read_substrate_workspace_file_returns_none_for_unknown_path(tmp_path) -> None:
    repo_path = tmp_path / ".vcscore"
    Store(str(repo_path))
    manager = open_or_init_default_world_storage(repo_path)
    workspace = WorkspaceSubstrateAdapter(manager)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    builder = substrate.repo.TreeBuilder()
    blob_oid = substrate.repo.create_blob(b"alpha\n")
    builder.insert("a.txt", blob_oid, pygit2.GIT_FILEMODE_BLOB)
    tree_oid = str(builder.write())
    payload = workspace_state_revision_payload(
        ({"path": "a.txt", "state": "present", "mode": 0o100644, "content_digest": _digest(b"alpha\n")},),
        byte_authority="tree-backed",
    )
    bundle = workspace.create_scan_candidate(
        operation_id="op-missing", payload=payload, parents=(), workspace_tree_oid=tree_oid
    )

    assert read_substrate_workspace_file(substrate.repo, bundle.candidate.head, "missing.txt") is None


def test_read_substrate_workspace_file_handles_nested_paths(tmp_path) -> None:
    repo_path = tmp_path / ".vcscore"
    Store(str(repo_path))
    manager = open_or_init_default_world_storage(repo_path)
    workspace = WorkspaceSubstrateAdapter(manager)
    substrate = manager.store(DEFAULT_WORKSPACE_STORE_ID)
    # Build src/main.py and an executable script.
    sub_blob = substrate.repo.create_blob(b"print('hi')\n")
    sub_builder = substrate.repo.TreeBuilder()
    sub_builder.insert("main.py", sub_blob, pygit2.GIT_FILEMODE_BLOB)
    src_tree_oid = sub_builder.write()
    exec_blob = substrate.repo.create_blob(b"#!/bin/sh\necho hi\n")
    root_builder = substrate.repo.TreeBuilder()
    root_builder.insert("src", src_tree_oid, pygit2.GIT_FILEMODE_TREE)
    root_builder.insert("run.sh", exec_blob, pygit2.GIT_FILEMODE_BLOB_EXECUTABLE)
    tree_oid = str(root_builder.write())
    payload = workspace_state_revision_payload(
        (
            {
                "path": "run.sh",
                "state": "present",
                "mode": 0o100755,
                "content_digest": _digest(b"#!/bin/sh\necho hi\n"),
            },
            {
                "path": "src/main.py",
                "state": "present",
                "mode": 0o100644,
                "content_digest": _digest(b"print('hi')\n"),
            },
        ),
        byte_authority="tree-backed",
    )
    bundle = workspace.create_scan_candidate(
        operation_id="op-nested", payload=payload, parents=(), workspace_tree_oid=tree_oid
    )

    sub_result = read_substrate_workspace_file(substrate.repo, bundle.candidate.head, "src/main.py")
    assert sub_result is not None
    assert sub_result[0] == b"print('hi')\n"
    assert sub_result[1] == pygit2.GIT_FILEMODE_BLOB

    exec_result = read_substrate_workspace_file(substrate.repo, bundle.candidate.head, "run.sh")
    assert exec_result is not None
    assert exec_result[0] == b"#!/bin/sh\necho hi\n"
    assert exec_result[1] == pygit2.GIT_FILEMODE_BLOB_EXECUTABLE


# --- VcsCore byte-source: tree-backed vs. fallback semantics ---


def test_vcscore_byte_source_returns_none_when_world_storage_uninitialized(tmp_path) -> None:
    """A VcsCore instance without any v2 ground world returns ``None`` so the
    filesystem substrate falls back to scalar reads. This pins the
    pre-Tranche-3 behavior under the new code path."""
    repo_path = tmp_path / ".vcscore"
    store = Store(str(repo_path))
    store.create_root_commit()
    mg = VcsCore(str(tmp_path), store=store)

    assert mg._read_v2_workspace_file_for_materialization("anything") is None


def test_vcscore_byte_source_returns_none_for_digest_only_ground_world(tmp_path) -> None:
    """When the ground world's workspace selection is digest-only, the byte
    source returns ``None`` to keep materialization on the scalar path until
    a tree-backed revision lands."""
    repo_path = tmp_path / ".vcscore"
    store = Store(str(repo_path))
    store.create_root_commit()
    mg = VcsCore(str(tmp_path), store=store)
    # Force lazy world-storage init without writing any selected world; the
    # byte source still has nothing to point at.
    mg._world_storage()
    assert mg._read_v2_workspace_file_for_materialization("anything") is None


# --- materialization resolves the real selected input before retaining its target ---


def _selected_workspace(root: Path) -> VcsCore:
    from ..support.builders import make_marker_filesystem_vcscore

    root.mkdir()
    initial = make_marker_filesystem_vcscore(root, activate=True)
    try:
        initial.exec("filesystem", "write", scope=initial.ground, path="shared.txt", content=b"from-scalar\n")
        initial.push()
    finally:
        initial.deactivate()
    mg = make_marker_filesystem_vcscore(root, activate=True)
    writer = mg.fork(mg.ground, "writer", hints={"isolated": True})
    mg.exec("filesystem", "write", scope=writer, path="shared.txt", content=b"from-substrate\n")
    mg.seal(writer)
    mg.select_retained_output(writer.name, parent=mg.ground)
    assert mg.store.read_workspace_file(mg.ground.ref, "shared.txt") == b"from-scalar\n"
    return mg


@pytest.mark.parametrize("strict", [None, "true"])
def test_materialization_prefers_real_selected_tree_over_scalar_ground(tmp_path, monkeypatch, strict) -> None:
    from vcs_core.substrates import STRICT_TREE_BACKED_MATERIALIZATION_ENV

    if strict is None:
        monkeypatch.delenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, raising=False)
    else:
        monkeypatch.setenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, strict)
    root = tmp_path / "workspace"
    mg = _selected_workspace(root)
    selected_world = mg.world_oid(mg.ground)
    try:
        mg.push()
        assert (root / "shared.txt").read_bytes() == b"from-substrate\n"
        assert mg.world_oid(mg.ground) == selected_world
        assert mg.store.read_workspace_file(mg.ground.ref, "shared.txt") == b"from-scalar\n"
        assert mg.push().total_operations == 0
    finally:
        mg.deactivate()


@pytest.mark.parametrize("strict", [None, "true"])
@pytest.mark.parametrize("missing", ["blob", "workspace-tree", "metadata"])
def test_missing_selected_objects_refuse_materialization_without_scalar_fallback(
    tmp_path, monkeypatch, strict, missing
) -> None:
    from vcs_core import InvalidRepositoryStateError
    from vcs_core.substrates import STRICT_TREE_BACKED_MATERIALIZATION_ENV
    from vcs_core.testing import SUBSTRATE_REVISION_METADATA_PATH, read_checkpoint, read_materialization_run

    from ..support.builders import make_marker_filesystem_vcscore

    if strict is None:
        monkeypatch.delenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, raising=False)
    else:
        monkeypatch.setenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, strict)
    root = tmp_path / "workspace"
    mg = _selected_workspace(root)
    try:
        source = mg._selected_workspace_tree()
        assert source is not None
        revision = source.repo[pygit2.Oid(hex=source.head)]
        tree = source.repo[pygit2.Oid(hex=source.tree_oid)]
        oid = {
            "blob": str(tree["shared.txt"].id),
            "workspace-tree": source.tree_oid,
            "metadata": str(revision.tree[SUBSTRATE_REVISION_METADATA_PATH].id),
        }[missing]
        checkpoint = read_checkpoint(mg.store._repo)[0]
        scalar_cursor = str(mg.store._repo.references[Store.MAT_REF].target)
        selected_world = mg.world_oid(mg.ground)
    finally:
        mg.deactivate()
    objects = list((root / ".vcscore").rglob(f"objects/{oid[:2]}/{oid[2:]}"))
    assert objects, "remove actual selected objects, including copies reached through alternates"
    for path in objects:
        path.unlink()
    # Reopen every ODB handle so cached objects cannot satisfy the refusal oracle.
    fresh = make_marker_filesystem_vcscore(root, activate=False)
    diagnostic = {
        "workspace-tree": "tree-backed substrate revision references unknown tree",
        "metadata": f"Cannot resolve selected workspace revision {source.head!r}",
        "blob": "Cannot reconstruct selected workspace",
    }[missing]
    with pytest.raises(InvalidRepositoryStateError, match=diagnostic):
        fresh.push()
    assert (root / "shared.txt").read_bytes() == b"from-scalar\n"
    assert read_checkpoint(fresh.store._repo)[0] == checkpoint
    assert str(fresh.store._repo.references[Store.MAT_REF].target) == scalar_cursor
    assert fresh.world_oid() == selected_world
    assert read_materialization_run(fresh.store.repo_path) is None


def _substitute_runtime(mg, **overrides) -> None:
    """Rebind the experimental runtime construction hooks for a bounded control."""
    from dataclasses import replace

    from vcs_core._substrate_runtime import RuntimeBoundSubstrate

    binding = replace(mg._runtime, **overrides)
    mg._runtime = binding
    for substrate in mg.lifecycle_substrates:
        if isinstance(substrate, RuntimeBoundSubstrate):
            substrate.bind_runtime(binding)


@pytest.mark.parametrize("strict", [None, "true"])
def test_supported_initial_scalar_input_materializes(tmp_path, monkeypatch, strict) -> None:
    from vcs_core.substrates import STRICT_TREE_BACKED_MATERIALIZATION_ENV

    from ..support.builders import make_marker_filesystem_vcscore

    if strict is None:
        monkeypatch.delenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, raising=False)
    else:
        monkeypatch.setenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, strict)
    root = tmp_path / "workspace"
    root.mkdir()
    mg = make_marker_filesystem_vcscore(root, activate=True)
    try:
        mg.exec("filesystem", "write", scope=mg.ground, path="initial.txt", content=b"initial\n")
        # None is the explicit supported initial-input branch. It is never a
        # response to corrupt selected state; that refusal is exercised above.
        _substitute_runtime(mg, selected_workspace_tree=lambda: None)
        mg.push()
        assert (root / "initial.txt").read_bytes() == b"initial\n"
        assert mg.push().total_operations == 0
    finally:
        mg.deactivate()


def test_legacy_per_file_hooks_cannot_override_selected_authority(tmp_path) -> None:
    root = tmp_path / "workspace"
    mg = _selected_workspace(root)
    try:
        _substitute_runtime(
            mg,
            ground_workspace_byte_source=lambda _path: (b"wrong-input", 0o100644),
            ground_workspace_is_tree_backed=lambda: False,
        )
        mg.push()
        assert (root / "shared.txt").read_bytes() == b"from-substrate\n"
    finally:
        mg.deactivate()


def test_selected_tree_does_not_enter_legacy_scalar_fallback(tmp_path) -> None:
    from vcs_core.substrates import reset_scalar_fallback_invocations, scalar_fallback_invocations

    reset_scalar_fallback_invocations()
    root = tmp_path / "workspace"
    mg = _selected_workspace(root)
    try:
        mg.push()
        assert (root / "shared.txt").read_bytes() == b"from-substrate\n"
        assert scalar_fallback_invocations() == 0
    finally:
        mg.deactivate()


def test_legacy_strict_mode_helper_reads_env_var(monkeypatch) -> None:
    """Pin the remaining helper's parsing, independently of the selected-input gate."""
    from vcs_core.substrates import (
        STRICT_TREE_BACKED_MATERIALIZATION_ENV,
        _strict_tree_backed_materialization_enabled,
    )

    monkeypatch.delenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, raising=False)
    assert _strict_tree_backed_materialization_enabled() is False
    for value in ("1", "true", "TRUE", "True", "  true  "):
        monkeypatch.setenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, value)
        assert _strict_tree_backed_materialization_enabled() is True
    for value in ("0", "false", "no", "off", "", "yes", "anything"):
        monkeypatch.setenv(STRICT_TREE_BACKED_MATERIALIZATION_ENV, value)
        assert _strict_tree_backed_materialization_enabled() is False


def test_ground_workspace_is_tree_backed_returns_false_without_world_storage(tmp_path) -> None:
    store = Store(str(tmp_path / ".vcscore"))
    store.create_root_commit()
    mg = VcsCore(str(tmp_path), store=store)
    assert mg._ground_workspace_is_tree_backed() is False
    assert mg._read_v2_workspace_file_for_materialization("anything") is None
