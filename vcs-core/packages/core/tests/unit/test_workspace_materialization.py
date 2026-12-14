# under-test: vcs_core._materialization_coordinator
"""Original selected workspace target survives physical failure and reconstruction."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pygit2
import pytest
from vcs_core import InvalidRepositoryStateError, Store, VcsCore, build_builtin_substrate_context
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.testing import (
    WORKSPACE_CHECKPOINT_REF,
    adopt_workspace_baseline,
    clear_dirty_flag,
    read_checkpoint,
    read_materialization_run,
    workspace_materialization_module,
    write_dirty_flag,
)


def _open(root: Path, *, activate: bool = True) -> VcsCore:
    root.mkdir(parents=True, exist_ok=True)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store, workspace=root, config={"backend": "copy"})
    mg = VcsCore(
        str(root),
        store=store,
        substrates=[MarkerSubstrate(context), FilesystemSubstrate(context), TaskTraceSubstrateDriver()],
    )
    if activate:
        mg.activate()
    return mg


def _selected(root: Path) -> VcsCore:
    root.mkdir(parents=True, exist_ok=True)
    for path, content in {"keep.txt": b"keep\n", "change.txt": b"old\n", "delete.txt": b"old\n"}.items():
        (root / path).write_bytes(content)
    initial = _open(root, activate=False)
    try:
        # Establish the same real checkpoint directly through supported worktree adoption.
        # These tests exercise the selected writer and subsequent materialization/recovery,
        # rather than repeated journaled construction of the three baseline files.
        initial.store.create_root_commit()
        adopt_workspace_baseline(initial.store, root, source="worktree")
    finally:
        initial.deactivate(warn_on_open_scopes=False)
    mg = _open(root)
    writer = mg.fork(mg.ground, "writer", hints={"isolated": True})
    mg.exec("filesystem", "write", scope=writer, path="change.txt", content=b"new\n")
    mg.exec("filesystem", "delete", scope=writer, path="delete.txt")
    mg.exec("filesystem", "write", scope=writer, path="tool.sh", content=b"exit 0\n", mode=0o100755)
    mg.seal(writer)
    mg.select_retained_output(writer.name, parent=mg.ground)
    return mg


def _files(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(root).as_posix(): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        for path in root.rglob("*")
        if path.is_file() and ".vcscore" not in path.relative_to(root).parts
    }


_EXPECTED = {"keep.txt": (b"keep\n", 0o644), "change.txt": (b"new\n", 0o644), "tool.sh": (b"exit 0\n", 0o755)}


def test_selected_files_materialize_and_repeat_after_reopen(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    try:
        rejected = mg.fork(mg.ground, "rejected", hints={"isolated": True})
        mg.exec("filesystem", "write", scope=rejected, path="rejected.txt", content=b"discarded")
        mg.seal(rejected)
        mg.discard_retained_output(rejected.name, parent=mg.ground)
        before_world = mg.world_oid(mg.ground)
        assert [(change.path, change.status) for phase in mg.plan_push().phases for change in phase.file_changes] == [
            ("change.txt", "modified"),
            ("delete.txt", "deleted"),
            ("tool.sh", "added"),
        ]
        mg.push()
        assert _files(tmp_path) == _EXPECTED
        assert mg.world_oid(mg.ground) == before_world
        assert mg.plan_push().total_operations == 0
        assert not any(ref.startswith("refs/vcscore/materialization-runs/") for ref in mg.store._repo.references)
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path)
    try:
        assert fresh.push().total_operations == 0
        later = fresh.fork(fresh.ground, "later", hints={"isolated": True})
        fresh.exec("filesystem", "write", scope=later, path="later.txt", content=b"later")
        fresh.seal(later)
        fresh.select_retained_output(later.name, parent=fresh.ground)
        assert [change.path for phase in fresh.plan_push().phases for change in phase.file_changes] == ["later.txt"]
        fresh.push()
        assert _files(tmp_path) == {**_EXPECTED, "later.txt": (b"later", 0o644)}
    finally:
        fresh.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize(
    "phase",
    [
        "zero",
        "partial",
        "complete",
        "checkpoint",
        "checkpoint-after",
        "scalar",
        "scalar-after",
        "cleanup",
        "retention-cleanup",
    ],
)
def test_original_target_recovers_after_physical_and_publication_failures(tmp_path: Path, phase: str) -> None:
    mg = _selected(tmp_path)
    original_world = mg.world_oid(mg.ground)
    baseline, _ = read_checkpoint(mg.store._repo)
    original_scalar = str(mg.store._repo.references[Store.MAT_REF].target)
    try:
        if phase == "zero":
            fault = patch("vcs_core._materialization_coordinator.apply_materialization", side_effect=OSError("zero"))
        elif phase == "partial":
            original_replace = Path.replace
            count = 0

            def replace(path: Path, target: str | Path) -> Path:
                nonlocal count
                result = original_replace(path, target)
                if path.name.startswith(".vcscore-materializing-"):
                    count += 1
                    if count == 1:
                        raise OSError("partial physical progress")
                return result

            fault = patch.object(Path, "replace", replace)
        elif phase == "complete":
            fault = patch(
                "vcs_core._materialization_coordinator.FileMaterializationState.mark_units_completed",
                side_effect=OSError("complete without ledger update"),
            )
        elif phase == "checkpoint":
            fault = patch("vcs_core.materialization.complete_workspace", side_effect=OSError("checkpoint publication"))
        elif phase == "scalar":
            fault = patch.object(Store, "_advance_materialized_to", side_effect=OSError("scalar cursor"))
        elif phase == "scalar-after":
            original_advance = Store._advance_materialized_to

            def advance(store: Store, target_oid: str, *, expected_baseline_oid: str) -> None:
                original_advance(store, target_oid, expected_baseline_oid=expected_baseline_oid)
                raise OSError("after scalar publication")

            fault = patch.object(Store, "_advance_materialized_to", advance)
        elif phase == "checkpoint-after":

            def complete(repo: pygit2.Repository, state: dict[str, object], workspace: Path) -> None:
                workspace_materialization_module.complete_workspace(repo, state, workspace)
                raise OSError("after checkpoint publication")

            fault = patch("vcs_core.materialization.complete_workspace", complete)
        elif phase == "retention-cleanup":

            def release(repo_path: str, run_id: str) -> None:
                repo = pygit2.Repository(repo_path)
                repo.references[f"refs/vcscore/materialization-runs/{run_id}/workspace"].delete()
                raise OSError("during retention cleanup")

            fault = patch.object(workspace_materialization_module, "release_run_retention", release)
        else:
            fault = patch(
                "vcs_core._materialization_coordinator.clear_materialization_run", side_effect=OSError("cleanup")
            )
        with fault, pytest.raises(OSError):
            mg.push()
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
        assert run.scalar_target_oid == original_scalar
        frozen_state = run.unit_state[run.planned_unit_ids[0]]
        checkpoint = str(frozen_state["checkpoint_oid"])
        _, frozen = read_checkpoint(mg.store._repo, checkpoint)
        assert frozen["identity"]["world_oid"] == original_world
        if phase in {"zero", "partial", "complete", "checkpoint"}:
            assert read_checkpoint(mg.store._repo)[0] == baseline
        if phase in {
            "complete",
            "checkpoint",
            "checkpoint-after",
            "scalar",
            "scalar-after",
            "cleanup",
            "retention-cleanup",
        }:
            assert _files(tmp_path) == _EXPECTED
    finally:
        mg.deactivate(warn_on_open_scopes=False)

    # A reconstructed recovery owner must not activate an unresolved dirty run.
    fresh = _open(tmp_path, activate=False)
    before = _files(tmp_path)
    if phase in {"zero", "partial"}:
        with pytest.raises(RuntimeError, match="physically incomplete"):
            fresh.recover_materialization(mode="verify")
        assert _files(tmp_path) == before
        with pytest.raises(InvalidRepositoryStateError, match="Force cannot safely abandon"):
            fresh.recover_materialization(mode="force")
        fresh.recover_materialization(mode="repair")
    else:
        fresh.recover_materialization(mode="verify")
    assert _files(tmp_path) == _EXPECTED
    assert read_checkpoint(fresh.store._repo)[0] == checkpoint
    assert str(fresh.store._repo.references[Store.MAT_REF].target) == original_scalar
    assert read_materialization_run(fresh.store.repo_path) is None
    assert not fresh.recover_materialization(mode="repair").run_present
    assert not fresh.recover_materialization(mode="verify").run_present
    activated = _open(tmp_path)
    try:
        assert activated.push().total_operations == 0
    finally:
        activated.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("kind", ["drift", "symlink", "directory"])
def test_unsupported_or_drifted_path_refuses_before_any_other_writes(tmp_path: Path, kind: str) -> None:
    mg = _selected(tmp_path)
    try:
        baseline, _ = read_checkpoint(mg.store._repo)
        with mg._patch_manager.guard():
            if kind == "drift":
                (tmp_path / "change.txt").write_bytes(b"external")
            elif kind == "symlink":
                (tmp_path / "tool.sh").symlink_to(tmp_path / "keep.txt")
            else:
                (tmp_path / "tool.sh").mkdir()
        with pytest.raises(RuntimeError, match="Refusing to materialize"):
            mg.push()
        assert (tmp_path / "delete.txt").read_bytes() == b"old\n"
        assert read_checkpoint(mg.store._repo)[0] == baseline
        assert read_materialization_run(mg.store.repo_path) is None
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def test_missing_checkpoint_and_old_run_formats_refuse_without_erasing_artifacts(tmp_path: Path) -> None:
    mg = _open(tmp_path)
    try:
        mg.store._repo.references[WORKSPACE_CHECKPOINT_REF].delete()
        with pytest.raises(InvalidRepositoryStateError, match="versioned completion checkpoint"):
            mg.push()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    ledger = tmp_path / ".vcscore/materialization-run.json"
    ledger.write_text(
        json.dumps(
            {"session_id": "old", "run_id": "old", "timestamp": 1.0, "planned_unit_ids": ["filesystem:workspace"]}
        )
    )
    before = ledger.read_bytes()
    fresh = _open(tmp_path, activate=False)
    for mode in ("repair", "verify", "force"):
        with pytest.raises(InvalidRepositoryStateError, match="original versioned run ledger"):
            fresh.recover_materialization(mode=mode)
        assert ledger.read_bytes() == before


def test_target_closure_is_local_retained_and_corruption_refuses_on_fresh_owner(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    try:
        with (
            patch("vcs_core._materialization_coordinator.apply_materialization", side_effect=OSError("zero")),
            pytest.raises(OSError),
        ):
            mg.push()
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
        state = run.unit_state[run.planned_unit_ids[0]]
        checkpoint = str(state["checkpoint_oid"])
        commit = mg.store._repo[pygit2.Oid(hex=checkpoint)]
        target_tree = mg.store._repo[commit.tree["workspace"].id]
        tool_oid = str(target_tree["tool.sh"].id)
        object_path = tmp_path / ".vcscore/objects" / tool_oid[:2] / tool_oid[2:]
        assert object_path.exists()
        object_path.unlink()
        before_ledger = (tmp_path / ".vcscore/materialization-run.json").read_bytes()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path, activate=False)
    before_files = _files(tmp_path)
    with pytest.raises(InvalidRepositoryStateError, match="required materialization objects"):
        fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == before_files
    assert (tmp_path / ".vcscore/materialization-run.json").read_bytes() == before_ledger


@pytest.mark.parametrize("required_input", ["selected", "baseline"])
def test_unreadable_required_input_on_fresh_owner_refuses_before_any_write(tmp_path: Path, required_input: str) -> None:
    mg = _selected(tmp_path)
    before = _files(tmp_path)
    cursor = read_checkpoint(mg.store._repo)[0]
    if required_input == "selected":
        source = mg._selected_workspace_tree()
        assert source is not None
        repo = source.repo
        tree = repo[pygit2.Oid(hex=source.tree_oid)]
        missing_oid = str(tree["tool.sh"].id)
    else:
        repo = mg.store._repo
        _, checkpoint = read_checkpoint(repo)
        tree = repo[pygit2.Oid(hex=checkpoint["identity"]["tree_oid"])]
        missing_oid = str(tree["delete.txt"].id)
    # The selected repository can read through ODB alternates. Remove every local
    # loose copy of this exact required object, then reconstruct all store handles.
    missing_objects = list((tmp_path / ".vcscore").rglob(f"objects/{missing_oid[:2]}/{missing_oid[2:]}"))
    assert missing_objects
    assert all(path.is_file() for path in missing_objects)
    mg.deactivate(warn_on_open_scopes=False)
    for missing_object in missing_objects:
        missing_object.unlink()
    fresh = _open(tmp_path, activate=False)
    diagnostic = (
        "Cannot reconstruct selected workspace" if required_input == "selected" else "required materialization objects"
    )
    with pytest.raises(InvalidRepositoryStateError, match=diagnostic):
        fresh.push()
    assert _files(tmp_path) == before
    assert str(fresh.store._repo.references[WORKSPACE_CHECKPOINT_REF].target) == cursor
    assert read_materialization_run(fresh.store.repo_path) is None


def test_later_selection_cannot_retarget_original_run_and_next_push_only_applies_remaining_work(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    original_world = mg.world_oid(mg.ground)
    ledger = tmp_path / ".vcscore/materialization-run.json"
    try:
        with (
            patch("vcs_core._materialization_coordinator.apply_materialization", side_effect=OSError("zero")),
            pytest.raises(OSError),
        ):
            mg.push()
        original_ledger = ledger.read_bytes()
        # Adversarial storage control only: normal admission blocks this later operation.
        # Hide then restore the exact original run so a real later selection can test binding.
        hidden = ledger.with_suffix(".adversarial-control")
        ledger.replace(hidden)
        clear_dirty_flag(mg.store.repo_path)
        try:
            later = mg.fork(mg.ground, "later", hints={"isolated": True})
            mg.exec("filesystem", "write", scope=later, path="later.txt", content=b"later")
            mg.seal(later)
            mg.select_retained_output(later.name, parent=mg.ground)
            later_world = mg.world_oid(mg.ground)
            assert later_world != original_world
        finally:
            hidden.replace(ledger)
            write_dirty_flag(mg.store.repo_path, "original-failed-run")
        assert ledger.read_bytes() == original_ledger
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path, activate=False)
    fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == _EXPECTED
    assert fresh._current_v2_world_oid(fresh._world_storage(), Store.GROUND_REF) == later_world
    _, checkpoint = read_checkpoint(fresh.store._repo)
    assert checkpoint["identity"]["world_oid"] == original_world
    active = _open(tmp_path)
    try:
        assert [change.path for phase in active.plan_push().phases for change in phase.file_changes] == ["later.txt"]
        active.push()
        assert _files(tmp_path) == {**_EXPECTED, "later.txt": (b"later", 0o644)}
    finally:
        active.deactivate(warn_on_open_scopes=False)


def test_partial_target_with_external_drift_preserves_original_run_without_more_writes(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    try:
        with (
            patch("vcs_core._materialization_coordinator.apply_materialization", side_effect=OSError("zero")),
            pytest.raises(OSError),
        ):
            mg.push()
        original_ledger = (tmp_path / ".vcscore/materialization-run.json").read_bytes()
        with mg._patch_manager.guard():
            (tmp_path / "change.txt").write_bytes(b"new\n")
            (tmp_path / "tool.sh").write_bytes(b"torn-or-drift")
        original_checkpoint = read_checkpoint(mg.store._repo)[0]
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path, activate=False)
    before = _files(tmp_path)
    for mode in ("verify", "repair"):
        with pytest.raises(InvalidRepositoryStateError, match=r"tool\.sh.*materialized baseline.*Preserve") as refused:
            fresh.recover_materialization(mode=mode)
        assert "outside the project" in str(refused.value)
        assert _files(tmp_path) == before
        assert (tmp_path / ".vcscore/materialization-run.json").read_bytes() == original_ledger
        assert read_checkpoint(fresh.store._repo)[0] == original_checkpoint


def test_init_adoption_sets_verified_checkpoint_and_unknown_existing_files_are_not_overwritten(tmp_path: Path) -> None:
    from vcs_core.testing import adopt_workspace_baseline

    (tmp_path / "existing.txt").write_bytes(b"existing")
    fresh = _open(tmp_path, activate=False)
    fresh.store.create_root_commit()
    _, initial = read_checkpoint(fresh.store._repo)
    assert initial["identity"]["source_kind"] == "initialized-baseline"
    assert not fresh.store.list_workspace_files(Store.MAT_REF)
    with pytest.raises(RuntimeError, match="worktree-not-adopted"):
        fresh.plan_push()
    assert (tmp_path / "existing.txt").read_bytes() == b"existing"
    adopt_workspace_baseline(fresh.store, tmp_path, source="worktree")
    active = _open(tmp_path)
    try:
        assert active.push().total_operations == 0
        assert (tmp_path / "existing.txt").read_bytes() == b"existing"
        _, completed = read_checkpoint(active.store._repo)
        assert completed["identity"]["source_kind"] == "selected"
    finally:
        active.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("fault", ["artifact", "ledger"])
def test_unpublished_preparation_failure_retires_only_new_artifacts(tmp_path: Path, fault: str) -> None:
    mg = _selected(tmp_path)
    baseline = read_checkpoint(mg.store._repo)[0]
    before = _files(tmp_path)
    try:
        if fault == "artifact":
            original = Path.write_text

            def write(path: Path, text: str, *args, **kwargs) -> int:
                if path.name == "workspace-input.json":
                    raise OSError("artifact preparation")
                return original(path, text, *args, **kwargs)

            failure = patch.object(Path, "write_text", write)
        else:
            failure = patch(
                "vcs_core._materialization_coordinator.write_materialization_run",
                side_effect=OSError("ledger publication"),
            )
        with failure, pytest.raises(OSError):
            mg.push()
        assert _files(tmp_path) == before
        assert read_checkpoint(mg.store._repo)[0] == baseline
        assert read_materialization_run(mg.store.repo_path) is None
        assert not any(ref.startswith("refs/vcscore/materialization-runs/") for ref in mg.store._repo.references)
        assert not list((tmp_path / ".vcscore/materialization-runs").glob("*"))
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("fault", ["artifact-missing", "artifact-mismatch", "scalar-mismatch", "retention-mismatch"])
def test_corrupt_original_run_refuses_before_physical_replay(tmp_path: Path, fault: str) -> None:
    mg = _selected(tmp_path)
    ledger = tmp_path / ".vcscore/materialization-run.json"
    try:
        with (
            patch("vcs_core._materialization_coordinator.apply_materialization", side_effect=OSError("zero")),
            pytest.raises(OSError),
        ):
            mg.push()
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
        artifact = tmp_path / ".vcscore/materialization-runs" / run.run_id / "workspace-input.json"
        if fault == "artifact-missing":
            artifact.unlink()
        elif fault == "artifact-mismatch":
            artifact.write_text("{}")
        else:
            data = json.loads(ledger.read_text())
            if fault == "scalar-mismatch":
                data["scalar_target_oid"] = str(mg.store._repo.references[WORKSPACE_CHECKPOINT_REF].target)
            else:
                data["unit_state"][run.planned_unit_ids[0]]["retention_prefix"] += "-foreign"
            ledger.write_text(json.dumps(data))
        before_ledger = ledger.read_bytes()
        before_cursor = read_checkpoint(mg.store._repo)[0]
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    before = _files(tmp_path)
    fresh = _open(tmp_path, activate=False)
    with pytest.raises((RuntimeError, InvalidRepositoryStateError)):
        fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == before
    assert ledger.read_bytes() == before_ledger
    assert read_checkpoint(fresh.store._repo)[0] == before_cursor


def test_prepared_target_retention_survives_coordination_gc(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    try:
        with (
            patch("vcs_core._materialization_coordinator.apply_materialization", side_effect=OSError("zero")),
            pytest.raises(OSError),
        ):
            mg.push()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    subprocess.run(
        ["git", "--git-dir", str(tmp_path / ".vcscore"), "gc", "--prune=now"], check=True, capture_output=True
    )
    subprocess.run(["git", "--git-dir", str(tmp_path / ".vcscore"), "fsck", "--full"], check=True, capture_output=True)
    fresh = _open(tmp_path, activate=False)
    fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == _EXPECTED


def test_ledger_publication_failure_after_atomic_publication_preserves_recoverable_original_input(
    tmp_path: Path,
) -> None:
    from vcs_core.testing import write_materialization_run

    mg = _selected(tmp_path)
    try:

        def publish_then_fail(repo_path: str, run) -> None:
            write_materialization_run(repo_path, run)
            raise OSError("reported failure after ledger publication")

        with (
            patch("vcs_core._materialization_coordinator.write_materialization_run", publish_then_fail),
            pytest.raises(OSError),
        ):
            mg.push()
        assert read_materialization_run(mg.store.repo_path) is not None
        assert not (tmp_path / ".vcscore/dirty").exists()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path, activate=False)
    fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == _EXPECTED


@pytest.mark.parametrize("mode", ["repair", "verify"])
def test_completed_recovery_retries_after_real_directory_cleanup_deleted_input(tmp_path: Path, mode: str) -> None:
    mg = _selected(tmp_path)
    original_rmdir = os.rmdir

    def fail_final_rmdir(path, *args, **kwargs) -> None:
        if Path(path).parent.name == "materialization-runs":
            assert not (Path(path) / "workspace-input.json").exists()
            raise OSError("final artifact directory removal")
        original_rmdir(path, *args, **kwargs)

    try:
        with patch.object(os, "rmdir", fail_final_rmdir), pytest.raises(OSError, match="final artifact directory"):
            mg.push()
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
        state = run.unit_state[run.planned_unit_ids[0]]
        assert read_checkpoint(mg.store._repo)[0] == state["checkpoint_oid"]
        assert str(mg.store._repo.references[Store.MAT_REF].target) == run.scalar_target_oid
        assert not (tmp_path / ".vcscore/materialization-runs" / run.run_id / "workspace-input.json").exists()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    before = _files(tmp_path)
    fresh = _open(tmp_path, activate=False)
    original_replace = Path.replace

    def refuse_physical_replacement(path: Path, target: str | Path) -> Path:
        if path.name.startswith(".vcscore-materializing-"):
            raise AssertionError("completed run replaced physical files")
        return original_replace(path, target)

    # Allow actual atomic ledger updates while refusing actual physical replacement.
    with patch.object(Path, "replace", refuse_physical_replacement):
        fresh.recover_materialization(mode=mode)
    assert _files(tmp_path) == before
    assert before == _EXPECTED
    assert read_materialization_run(fresh.store.repo_path) is None
    assert not (tmp_path / ".vcscore/materialization-runs" / run.run_id).exists()
    assert fresh.recover_materialization(mode=mode).run_present is False


@pytest.mark.parametrize("mode", ["repair", "verify"])
def test_missing_artifact_refuses_until_both_exact_completion_cursors_are_published(tmp_path: Path, mode: str) -> None:
    mg = _open(tmp_path)
    try:
        mg.exec("filesystem", "write", scope=mg.ground, path="initial.txt", content=b"initial")
        with (
            patch.object(Store, "_advance_materialized_to", side_effect=OSError("scalar publication")),
            pytest.raises(OSError),
        ):
            mg.push()
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
        assert run.scalar_baseline_oid != run.scalar_target_oid
        state = run.unit_state[run.planned_unit_ids[0]]
        assert read_checkpoint(mg.store._repo)[0] == state["checkpoint_oid"]
        (tmp_path / ".vcscore/materialization-runs" / run.run_id / "workspace-input.json").unlink()
        original_ledger = (tmp_path / ".vcscore/materialization-run.json").read_bytes()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    before = _files(tmp_path)
    fresh = _open(tmp_path, activate=False)
    with pytest.raises(InvalidRepositoryStateError, match="missing before completion"):
        fresh.recover_materialization(mode=mode)
    assert _files(tmp_path) == before
    assert (tmp_path / ".vcscore/materialization-run.json").read_bytes() == original_ledger
    assert str(fresh.store._repo.references[Store.MAT_REF].target) == run.scalar_baseline_oid


def _unrelated_scalar_commit(repo: pygit2.Repository) -> pygit2.Oid:
    baseline = repo[repo.references[Store.MAT_REF].target]
    signature = pygit2.Signature("review-control", "review-control@example.invalid")
    return repo.create_commit(
        None, signature, signature, "unrelated coordination cursor\n", baseline.tree_id, [baseline.id]
    )


@pytest.mark.parametrize("mode", ["repair", "verify"])
@pytest.mark.parametrize("physical", ["zero", "complete"])
def test_conflicting_scalar_cursor_refuses_before_replay_or_checkpoint_publication(
    tmp_path: Path, mode: str, physical: str
) -> None:
    mg = _selected(tmp_path)
    try:
        failed_boundary = (
            "apply_materialization" if physical == "zero" else "FileMaterializationState.mark_units_completed"
        )
        with (
            patch(f"vcs_core._materialization_coordinator.{failed_boundary}", side_effect=OSError("admitted run")),
            pytest.raises(OSError),
        ):
            mg.push()
        original_checkpoint = read_checkpoint(mg.store._repo)[0]
        mg.store._repo.references[Store.MAT_REF].set_target(_unrelated_scalar_commit(mg.store._repo))
        original_ledger = (tmp_path / ".vcscore/materialization-run.json").read_bytes()
        scalar_cursor = str(mg.store._repo.references[Store.MAT_REF].target)
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    before = _files(tmp_path)
    fresh = _open(tmp_path, activate=False)
    with pytest.raises(InvalidRepositoryStateError, match="coordination cursor differs"):
        fresh.recover_materialization(mode=mode)
    assert _files(tmp_path) == before
    assert read_checkpoint(fresh.store._repo)[0] == original_checkpoint
    assert str(fresh.store._repo.references[Store.MAT_REF].target) == scalar_cursor
    assert (tmp_path / ".vcscore/materialization-run.json").read_bytes() == original_ledger


@pytest.mark.parametrize("ref_suffix", ["/workspace", "/scalar_baseline_oid", "/unknown/preserved", ""])
def test_retention_namespace_collision_preserves_preexisting_refs_without_run_directory(
    tmp_path: Path, ref_suffix: str
) -> None:
    mg = _selected(tmp_path)
    run_id = "123456abcdef"
    prefix = f"refs/vcscore/materialization-runs/{run_id}"
    try:
        checkpoint, _ = read_checkpoint(mg.store._repo)
        mg.store._repo.references.create(prefix + ref_suffix, pygit2.Oid(hex=checkpoint))
        before_refs = {ref: str(mg.store._repo.references[ref].target) for ref in mg.store._repo.references}
        before = _files(tmp_path)
        assert not (tmp_path / ".vcscore/materialization-runs" / run_id).exists()
        with (
            patch("vcs_core._materialization_coordinator.uuid.uuid4", return_value=SimpleNamespace(hex=run_id)),
            pytest.raises(InvalidRepositoryStateError, match="collides with existing retention refs"),
        ):
            mg.push()
        assert _files(tmp_path) == before
        assert {ref: str(mg.store._repo.references[ref].target) for ref in mg.store._repo.references} == before_refs
        assert read_materialization_run(mg.store.repo_path) is None
        assert not (tmp_path / ".vcscore/materialization-runs" / run_id).exists()
    finally:
        mg.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("mode", ["repair", "verify"])
@pytest.mark.parametrize("artifact_kind", ["dangling-link", "corrupt-json", "directory-link"])
def test_completed_corrupt_artifacts_refuse_without_erasing_evidence(
    tmp_path: Path, mode: str, artifact_kind: str
) -> None:
    mg = _selected(tmp_path)
    try:
        with (
            patch("vcs_core._materialization_coordinator.clear_materialization_run", side_effect=OSError("cleanup")),
            pytest.raises(OSError, match="cleanup"),
        ):
            mg.push()
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
        directory = tmp_path / ".vcscore/materialization-runs" / run.run_id
        artifact = directory / "workspace-input.json"
        if artifact_kind == "dangling-link":
            artifact.unlink()
            artifact.symlink_to(directory / "absent.json")
        elif artifact_kind == "corrupt-json":
            artifact.write_text("{broken")
        else:
            moved = directory.with_name("preserved-input")
            directory.rename(moved)
            directory.symlink_to(moved, target_is_directory=True)
        ledger = (tmp_path / ".vcscore/materialization-run.json").read_bytes()
        checkpoint = read_checkpoint(mg.store._repo)[0]
        scalar = str(mg.store._repo.references[Store.MAT_REF].target)
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    before = _files(tmp_path)
    fresh = _open(tmp_path, activate=False)
    with pytest.raises(InvalidRepositoryStateError, match="artifact"):
        fresh.recover_materialization(mode=mode)
    assert _files(tmp_path) == before
    assert (tmp_path / ".vcscore/materialization-run.json").read_bytes() == ledger
    assert read_checkpoint(fresh.store._repo)[0] == checkpoint
    assert str(fresh.store._repo.references[Store.MAT_REF].target) == scalar
    if artifact_kind == "dangling-link":
        assert artifact.is_symlink()
    elif artifact_kind == "corrupt-json":
        assert artifact.read_text() == "{broken"
    else:
        assert directory.is_symlink()
        assert (moved / "workspace-input.json").is_file()
