"""Selected workspace bytes are the input to reconstructed filesystem carriers."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pygit2
import pytest
from vcs_core import Store, UnsupportedOverlayEntryError, VcsCore, build_builtin_substrate_context
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.testing import SUBSTRATE_REVISION_METADATA_PATH


def _coordinator(root: Path, backend: str) -> VcsCore:
    root.mkdir(parents=True, exist_ok=True)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store, workspace=root, config={"backend": backend})
    return VcsCore(
        str(root),
        substrates=[MarkerSubstrate(context), FilesystemSubstrate(context), TaskTraceSubstrateDriver()],
        store=store,
    )


def _read_input(mg: VcsCore, name: str) -> dict[str, tuple[bytes, int]]:
    reader = mg.fork(mg.ground, name, hints={"isolated": True})
    try:
        working = mg.overlay_mount_path_for_scope(reader)
        return {
            path.relative_to(working).as_posix(): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
            for path in working.rglob("*")
            if path.is_file()
        }
    finally:
        mg.discard(reader)


@pytest.mark.parametrize("leaf", ["data", "data/item"])
def test_unrepresentable_child_never_seals_or_merges(tmp_path: Path, leaf: str) -> None:
    root = tmp_path / "workspace"
    with _coordinator(root, "copy") as initial:
        initial.exec("filesystem", "write", scope=initial.ground, path=leaf, content=b"old")
        initial.push()
    with _coordinator(root, "copy") as mg:
        before = mg.world_oid(mg.ground)
        child = mg.fork(mg.ground, "rejected", hints={"isolated": True})
        layer = mg.overlay_mount_path_for_scope(child)
        data = layer / "data"
        # No earlier unrelated effect may sneak into the child before refusal.
        (layer / "a").write_text("unrelated")
        (layer / leaf).unlink()
        if leaf == "data":
            data.mkdir()
            (data / "item").write_text("new")
        else:
            data.rmdir()
            data.write_text("new")
        child_before = mg.store.resolve_to_commit(child.ref).id
        with pytest.raises(UnsupportedOverlayEntryError, match="replacement at 'data'"):
            mg.seal(child)
        with pytest.raises(UnsupportedOverlayEntryError, match="replacement at 'data'"):
            mg.merge(child, mg.ground)
        assert mg.store.resolve_to_commit(child.ref).id == child_before
        assert mg.world_oid(mg.ground) == before
        assert not mg.list_retained_outputs(parent=mg.ground)
        assert mg.discard(child) == child.name
        assert not layer.exists()
        assert not mg.store.ref_exists(child.ref)
        assert mg.store.scope_registry_entry(child.name, status="discarded") is not None
        assert not mg.recovery_inventory().items
        assert mg.world_oid(mg.ground) == before
    assert (root / leaf).read_bytes() == b"old"
    assert not (root / "a").exists()
    with _coordinator(root, "copy") as reopened:
        successor = reopened.fork(reopened.ground, "successor", hints={"isolated": True})
        (reopened.overlay_mount_path_for_scope(successor) / leaf).write_bytes(b"ordinary")
        assert reopened.seal(successor).handoff.changed_paths == (leaf,)
        reopened.select_retained_output(successor.name, parent=reopened.ground)
        reopened.push()
        assert (root / leaf).read_bytes() == b"ordinary"
        assert reopened.plan_push().physical_writes == 0


@pytest.mark.parametrize("mismatch", ["different-instance", "retained"])
def test_discard_refuses_a_different_child_until_original_evidence_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    root = tmp_path / "workspace"
    with _coordinator(root, "copy") as initial:
        initial.exec("filesystem", "write", scope=initial.ground, path="data", content=b"old")
        initial.push()
    with _coordinator(root, "copy") as mg:
        child = mg.fork(mg.ground, "rejected", hints={"isolated": True})
        layer = mg.overlay_mount_path_for_scope(child)
        data = layer / "data"
        data.unlink()
        data.mkdir()
        (data / "item").write_text("replacement")
        registry = mg.store.require_scope_registry_projection()
        original = registry.entries_by_ref[child.ref]
        different = (
            replace(original, instance_id="different")
            if mismatch == "different-instance"
            else replace(original, status="retained")
        )
        stale = replace(registry, entries_by_ref={child.ref: different})
        with monkeypatch.context() as patch:
            patch.setattr(mg.store, "require_scope_registry_projection", lambda: stale)
            with pytest.raises(UnsupportedOverlayEntryError, match="file-to-directory"):
                mg.discard(child)
            assert mg.store.ref_exists(child.ref)
            assert (data / "item").read_text() == "replacement"
        assert mg.recover_lifecycle() == child.name
        assert mg.recover_lifecycle() is None
        assert not mg.store.ref_exists(child.ref)
        assert not layer.exists()
        assert (root / "data").read_bytes() == b"old"


def _select_workspace(root: Path, backend: str) -> tuple[str, str]:
    initial = _coordinator(root, backend)
    initial.activate()
    try:
        for path, content in {"keep.txt": b"keep\n", "change.txt": b"old\n", "delete.txt": b"old\n"}.items():
            initial.exec("filesystem", "write", scope=initial.ground, path=path, content=content)
        initial.push()
    finally:
        initial.deactivate(warn_on_open_scopes=False)

    mg = _coordinator(root, backend)
    mg.activate()
    try:
        writer = mg.fork(mg.ground, "writer", hints={"isolated": True})
        mg.exec("filesystem", "write", scope=writer, path="change.txt", content=b"new\n")
        mg.exec("filesystem", "delete", scope=writer, path="delete.txt")
        mg.exec("filesystem", "write", scope=writer, path="bin/tool", content=b"exit 0\n", mode=0o100755)
        mg.seal(writer)
        selection = mg.select_retained_output(writer.name, parent=mg.ground)
        assert selection.settlement.action == "selected"
        assert _read_input(mg, "immediate-reader") == _EXPECTED_INPUT
        # Scalar ground deliberately remains stale; deletion must never revive it.
        assert mg.store.read_workspace_file(mg.ground.ref, "delete.txt") == b"old\n"
        assert mg.store.read_workspace_file(mg.ground.ref, "change.txt") == b"old\n"
        rejected = mg.fork(mg.ground, "rejected", hints={"isolated": True})
        mg.exec("filesystem", "write", scope=rejected, path="rejected.txt", content=b"discarded\n")
        mg.seal(rejected)
        mg.discard_retained_output(rejected.name, parent=mg.ground)
        return selection.parent_world_after, selection.output_world_oid
    finally:
        mg.deactivate(warn_on_open_scopes=False)


_EXPECTED_INPUT = {
    "keep.txt": (b"keep\n", 0o644),
    "change.txt": (b"new\n", 0o644),
    "bin/tool": (b"exit 0\n", 0o755),
}

_CHILD_READER = """
import json, stat, sys
from pathlib import Path
from vcs_core import Store, VcsCore, build_builtin_substrate_context
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
root = Path(sys.argv[1])
store = Store(str(root / '.vcscore'))
ctx = build_builtin_substrate_context(store, workspace=root, config={'backend': sys.argv[2]})
mg = VcsCore(str(root), substrates=[MarkerSubstrate(ctx), FilesystemSubstrate(ctx), TaskTraceSubstrateDriver()], store=store)
mg.activate()
try:
    scope = mg.fork(mg.ground, 'process-reader', hints={'isolated': True})
    try:
        working = mg.overlay_mount_path_for_scope(scope)
        files = {p.relative_to(working).as_posix(): [p.read_text(), stat.S_IMODE(p.stat().st_mode)]
                 for p in working.rglob('*') if p.is_file()}
        print(json.dumps({'world': mg.world_oid(mg.ground), 'files': files,
                          'selected': [r.scope_name for r in mg.list_retained_outputs(parent=mg.ground, state='selected')]}))
    finally:
        mg.discard(scope)
finally:
    mg.deactivate(warn_on_open_scopes=False)
"""

_CHILD_REFUSAL = """
import sys
from pathlib import Path
import pygit2
from vcs_core import InvalidRepositoryStateError, Store, VcsCore, build_builtin_substrate_context
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.testing import DEFAULT_GROUND_REF
root = Path(sys.argv[1])
store = Store(str(root / '.vcscore'))
ctx = build_builtin_substrate_context(store, workspace=root, config={'backend': sys.argv[2]})
mg = VcsCore(str(root), substrates=[MarkerSubstrate(ctx), FilesystemSubstrate(ctx), TaskTraceSubstrateDriver()], store=store)
try:
    mg.activate()
except InvalidRepositoryStateError:
    assert mg._filesystem_overlay_substrate()._backend is None
    assert str(pygit2.Repository(sys.argv[4]).references[DEFAULT_GROUND_REF].target) == sys.argv[3]
    assert mg.store.scope_registry_entry('writer', status='retained') is not None
else:
    mg.deactivate(warn_on_open_scopes=False)
    raise AssertionError('unreadable selected input was admitted')
"""


@pytest.mark.parametrize(
    "backend",
    [
        "copy",
        pytest.param(
            "clonefile", marks=pytest.mark.skipif(sys.platform != "darwin", reason="clonefile requires macOS")
        ),
    ],
)
def test_selected_workspace_is_input_after_repeated_and_process_reconstruction(tmp_path: Path, backend: str) -> None:
    root = tmp_path / "workspace"
    selected_world, output_world = _select_workspace(root, backend)
    for number in range(2):
        fresh = _coordinator(root, backend)
        fresh.activate()
        try:
            assert _read_input(fresh, f"reader-{number}") == _EXPECTED_INPUT
            assert fresh.world_oid(fresh.ground) == selected_world
            assert fresh.retained_workspace_handle("writer").output_world_oid == output_world
            assert [row.scope_name for row in fresh.list_retained_outputs(parent=fresh.ground, state="selected")] == [
                "writer"
            ]
        finally:
            fresh.deactivate(warn_on_open_scopes=False)

    completed = subprocess.run(
        [sys.executable, "-c", _CHILD_READER, str(root), backend],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(completed.stdout) == {
        "world": selected_world,
        "files": {path: [content.decode(), mode] for path, (content, mode) in _EXPECTED_INPUT.items()},
        "selected": ["writer"],
    }


@pytest.mark.parametrize(
    "backend",
    [
        "copy",
        pytest.param(
            "clonefile", marks=pytest.mark.skipif(sys.platform != "darwin", reason="clonefile requires macOS")
        ),
    ],
)
@pytest.mark.parametrize("missing", ["revision", "metadata", "workspace-tree", "nested-tree", "blob"])
def test_unreadable_selected_input_refuses_with_fresh_handle_despite_cached_snapshot(
    tmp_path: Path, backend: str, missing: str
) -> None:
    root = tmp_path / "workspace"
    selected_world, _output_world = _select_workspace(root, backend)
    fresh = _coordinator(root, backend)
    fresh.activate()
    try:
        source = fresh._selected_workspace_tree()
        assert source is not None
        assert (root / ".vcscore/runtime/snapshots" / source.tree_oid / "root/bin/tool").is_file()
        commit = source.repo[pygit2.Oid(hex=source.head)]
        tree = source.repo[pygit2.Oid(hex=source.tree_oid)]
        oid = {
            "revision": source.head,
            "metadata": str(commit.tree[SUBSTRATE_REVISION_METADATA_PATH].id),
            "workspace-tree": source.tree_oid,
            "nested-tree": str(tree["bin"].id),
            "blob": str(tree["change.txt"].id),
        }[missing]
        object_roots = [root / ".vcscore/objects", Path(source.repo.path) / "objects"]
        world_repo = fresh._world_storage().world_store.repo.path
    finally:
        fresh.deactivate(warn_on_open_scopes=False)
    removed = False
    for objects in object_roots:
        object_path = objects / oid[:2] / oid[2:]
        if object_path.is_file():
            object_path.unlink()
            removed = True
    assert removed, f"fault must remove the real selected {missing} object"

    # A separate process cannot satisfy the negative control from libgit2's
    # previously opened object handles or a rendered cache.
    subprocess.run(
        [sys.executable, "-c", _CHILD_REFUSAL, str(root), backend, selected_world, world_repo],
        check=True,
        capture_output=True,
        text=True,
    )


def test_missing_existing_world_installation_registry_refuses_scalar_fallback(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    selected_world, _output_world = _select_workspace(root, "copy")
    fresh = _coordinator(root, "copy")
    fresh.activate()
    try:
        world_repo = fresh._world_storage().world_store.repo.path
    finally:
        fresh.deactivate(warn_on_open_scopes=False)
    (root / ".vcscore/world-vectors/world-stores.json").unlink()
    subprocess.run(
        [sys.executable, "-c", _CHILD_REFUSAL, str(root), "copy", selected_world, world_repo],
        check=True,
        capture_output=True,
        text=True,
    )


def test_direct_builtin_initialization_preserves_scalar_snapshot(tmp_path: Path) -> None:
    store = Store(str(tmp_path / ".vcscore"))
    store.create_root_commit()
    child = store.fork(store.GROUND_REF, "initial")
    store._emit_effect(
        child,
        "FileCreate",
        {"path": "initial.txt"},
        workspace_changes=[("initial.txt", b"initial\n")],
        substrate="filesystem",
    )
    store.merge(child, store.GROUND_REF)
    context = build_builtin_substrate_context(store, workspace=tmp_path, config={"backend": "copy"})
    filesystem = FilesystemSubstrate(context)
    filesystem.activate()
    try:
        assert (filesystem.overlay_mount_path("ground") / "initial.txt").read_bytes() == b"initial\n"
        assert not (tmp_path / ".vcscore/world-vectors/world-stores.json").exists()
    finally:
        filesystem.deactivate()
