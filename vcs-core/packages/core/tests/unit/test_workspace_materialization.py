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
from vcs_core.runtime_api import initialize_project, repository_path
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
    store = (
        Store.open_existing(str(repository_path(root))) if (root / ".git").exists() else Store(str(root / ".vcscore"))
    )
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
    _adopt(root)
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
            original_replace = os.replace
            count = 0

            def replace(path: str | Path, target: str | Path, **kwargs) -> None:
                nonlocal count
                original_replace(path, target, **kwargs)
                if Path(path).name.startswith(".vcscore-materializing-"):
                    count += 1
                    if count == 1:
                        raise OSError("partial physical progress")

            fault = patch.object(os, "replace", replace)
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
            write_dirty_flag(mg.store.repo_path, json.loads(original_ledger)["session_id"])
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
            if run.phase == "inputs_protected":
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
            raise OSError(5, "final artifact directory removal")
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
    original_replace = os.replace

    def refuse_physical_replacement(path: str | Path, target: str | Path, **kwargs) -> None:
        if Path(path).name.startswith(".vcscore-materializing-"):
            raise AssertionError("completed run replaced physical files")
        original_replace(path, target, **kwargs)

    # Allow actual atomic ledger updates while refusing actual physical replacement.
    with patch.object(os, "replace", refuse_physical_replacement):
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


def _git(root: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=Fixtures", "-c", "user.email=fixtures@example.invalid", *args]
    )


def _adopt(root: Path) -> None:
    if (root / ".git").exists():
        assert initialize_project(root, adoption="worktree").workspace_id
        assert not (root / ".vcscore").exists()
        return
    owner = _open(root, activate=False)
    try:
        owner.store.create_root_commit()
        adopt_workspace_baseline(owner.store, root, source="worktree")
    finally:
        owner.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("split", [False, True])
def test_read_only_git_index_checks(tmp_path: Path, split: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    _git(tmp_path, "init", "-q")
    tracked = tmp_path / "tracked"
    tracked.write_bytes(b"original")
    _git(tmp_path, "add", "tracked")
    _git(tmp_path, "commit", "-qm", "initial")
    if split:
        _git(tmp_path, "update-index", "--split-index")
    index = tmp_path / ".git/index"
    common = list(index.parent.glob("sharedindex.*"))
    assert bool(common) is split
    if split:
        # The only shared index in this fixture is the one Git may refresh.
        assert common == [tmp_path / os.fsdecode(_git(tmp_path, "rev-parse", "--shared-index-path").strip())]
    # Git must re-check contents. Disable timestamp refresh of the main index only.
    os.utime(tracked, (100, 100))
    original = index.read_bytes(), index.stat().st_mtime_ns
    shared = {path: path.read_bytes() for path in common}
    external = workspace_materialization_module.ExternalWorkspace(tmp_path)
    assert not external.git_index_blockers()
    assert not external.git_status_blockers()
    assert external.read_worktree_source()["tracked"].content == b"original"
    assert (index.read_bytes(), index.stat().st_mtime_ns) == original
    assert {path: path.read_bytes() for path in index.parent.glob("sharedindex.*")} == shared


@pytest.mark.parametrize("unborn", [False, True])
@pytest.mark.parametrize("entry", ["intent", "removed-intent", "staged-empty", "staged"])
def test_index_admission_blocks_intent_and_staged(tmp_path: Path, unborn: bool, entry: str) -> None:
    _git(tmp_path, "init", "-q")
    if not unborn:
        _git(tmp_path, "commit", "--allow-empty", "-qm", "initial")
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "outside").write_text("external")
    _git(tmp_path, "add", "-N", "outside")
    draft = root / "draft"
    draft.write_text("" if entry == "staged-empty" else "untracked")
    external = workspace_materialization_module.ExternalWorkspace(root)
    assert not external.git_index_blockers()
    if "intent" in entry:
        _git(root, "add", "-N", "draft")
        if entry == "removed-intent":
            draft.unlink()
    else:
        _git(root, "add", "draft")
    expected = "git-intent-to-add" if "intent" in entry else "git-index-dirty"
    index = (tmp_path / ".git/index").read_bytes()
    assert [(item.path, item.reason) for item in external.git_index_blockers()] == [("draft", expected)]
    for source in ("worktree", "git-head"):
        with pytest.raises(ValueError, match=expected):
            external.preflight_adoption(source)
    assert (tmp_path / ".git/index").read_bytes() == index


@pytest.mark.parametrize("mode", [0o600, 0o644, 0o700, 0o755])
def test_private_modes_survive_replacement_and_restart(tmp_path: Path, mode: int) -> None:
    path = tmp_path / "document"
    path.write_bytes(b"old")
    path.chmod(mode)
    _adopt(tmp_path)
    mg = _open(tmp_path)
    try:
        child = mg.fork(mg.ground, "change", hints={"isolated": True})
        (mg.overlay_mount_path_for_scope(child) / "document").write_bytes(b"selected")
        mg.seal(child)
        mg.select_retained_output(child.name, parent=mg.ground)
        mg.push()
        assert path.read_bytes() == b"selected"
        assert stat.S_IMODE(path.stat().st_mode) == mode
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path)
    try:
        assert fresh.plan_push().total_operations == 0
        with fresh._patch_manager.guard():
            path.chmod(mode ^ (0o44 if mode in {0o600, 0o644} else 0o55))
        with pytest.raises(InvalidRepositoryStateError, match="permissions"):
            fresh.push()
    finally:
        fresh.deactivate(warn_on_open_scopes=False)


@pytest.mark.parametrize("when", ["before", "delete", "rename"])
def test_tracked_removal_is_verified_but_drift_still_blocks(tmp_path: Path, when: str) -> None:
    _git(tmp_path, "init", "-q")
    for name in ("old", "keep"):
        (tmp_path / name).write_bytes(b"original")
    _git(tmp_path, "add", "old", "keep")
    _git(tmp_path, "commit", "-qm", "initial")
    if when == "before":
        (tmp_path / "old").unlink()
    _adopt(tmp_path)
    mg = _open(tmp_path)
    try:
        if when != "before":
            child = mg.fork(mg.ground, "remove", hints={"isolated": True})
            root = mg.overlay_mount_path_for_scope(child)
            if when == "delete":
                (root / "old").unlink()
            else:
                (root / "old").rename(root / "renamed")
            mg.seal(child)
            mg.select_retained_output(child.name, parent=mg.ground)
            mg.push()
        assert mg.plan_push().total_operations == 0
        assert mg.push().total_operations == 0
        assert not (tmp_path / "old").exists()
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    (tmp_path / "old").write_bytes(b"outside")
    fresh = _open(tmp_path, activate=False)
    with pytest.raises((RuntimeError, InvalidRepositoryStateError), match="old"):
        fresh.plan_push()
    (tmp_path / "old").unlink()
    (tmp_path / "keep").unlink()
    with pytest.raises((RuntimeError, InvalidRepositoryStateError), match="keep"):
        fresh.plan_push()


@pytest.mark.parametrize("case", ["same", "changed", "parent"])
def test_case_only_change_never_starts_an_ambiguous_checkout(tmp_path: Path, case: str) -> None:
    _git(tmp_path, "init", "-q")
    source = "data/item" if case == "parent" else "data"
    target = "Data/item" if case == "parent" else "Data"
    (tmp_path / source).parent.mkdir(exist_ok=True)
    (tmp_path / source).write_bytes(b"original")
    (tmp_path / "a").write_bytes(b"independent")
    _git(tmp_path, "add", "data", "a")
    _git(tmp_path, "commit", "-qm", "initial")
    alias = (tmp_path / target).exists()
    _adopt(tmp_path)
    mg = _open(tmp_path)
    try:
        child = mg.fork(mg.ground, "rename", hints={"isolated": True})
        root = mg.overlay_mount_path_for_scope(child)
        (root / "a").write_bytes(b"changed")
        (root / "data").rename(root / "Data")
        if case == "changed":
            (root / target).write_bytes(b"new")
        mg.seal(child)
        mg.select_retained_output(child.name, parent=mg.ground)
        if alias:
            for invoke in (mg.plan_push, mg.push):
                with pytest.raises(InvalidRepositoryStateError, match="ambiguous") as error:
                    invoke()
                assert "data" in str(error.value)
                assert "Data" in str(error.value)
                assert (tmp_path / source).read_bytes() == b"original"
                assert (tmp_path / "a").read_bytes() == b"independent"
                assert read_materialization_run(mg.store.repo_path) is None
        else:
            mg.push()
            assert (tmp_path / target).exists()
            assert not (tmp_path / source).exists()
            assert mg.push().total_operations == 0
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def _stop_on_first_file(mg: VcsCore, *, after: bool, repair: bool = False) -> None:
    original = os.replace

    def fail(source, destination, **options):
        if Path(source).name.startswith(".vcscore-materializing-"):
            if after:
                original(source, destination, **options)
            raise OSError("file replacement boundary")
        original(source, destination, **options)

    with patch.object(os, "replace", fail), pytest.raises(OSError, match="file replacement boundary"):
        if repair:
            mg.recover_materialization(mode="repair")
        else:
            mg.push()


@pytest.mark.parametrize("stop", ["staged", "replaced", "reverted", "substituted"])
def test_repair_requires_exact_file_attempt_evidence(tmp_path: Path, stop: str) -> None:
    mg = _selected(tmp_path)
    try:
        _stop_on_first_file(mg, after=stop in {"replaced", "reverted"})
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    temp = list(tmp_path.glob(".vcscore-materializing-*"))
    assert len(temp) == (1 if stop in {"staged", "substituted"} else 0)
    if stop == "substituted":
        parked = tmp_path.parent / (tmp_path.name + "-parked")
        temp[0].rename(parked)
        temp[0].write_bytes(parked.read_bytes())
    if stop == "reverted":
        (tmp_path / "change.txt").write_bytes(b"old\n")
    fresh = _open(tmp_path, activate=False)
    report = fresh._materialization.inspect_interrupted_push()
    assert report is not None
    assert report.recovery["verdict"] == ("unknown" if stop in {"reverted", "substituted"} else "outstanding")
    actions = {path.path: path.action for path in report.checkout}
    assert (
        actions["change.txt"]
        == {"staged": "replace", "replaced": "completed", "reverted": "unknown", "substituted": "unknown"}[stop]
    )
    assert actions["delete.txt"] == "delete"
    assert actions["tool.sh"] == "create"
    if stop == "staged":
        original = temp[0].stat()
        _stop_on_first_file(fresh, after=False, repair=True)
        assert os.path.samestat(original, temp[0].stat())
        fresh = _open(tmp_path, activate=False)
    if stop in {"reverted", "substituted"}:
        checkpoint = read_checkpoint(fresh.store._repo)[0]
        before = _files(tmp_path)
        for _ in range(2):
            with pytest.raises(InvalidRepositoryStateError, match=r"completed write|owned staging"):
                fresh.recover_materialization(mode="repair")
            assert _files(tmp_path) == before
            assert read_checkpoint(fresh.store._repo)[0] == checkpoint
            assert read_materialization_run(fresh.store.repo_path) is not None
        return
    fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == _EXPECTED
    assert not list(tmp_path.glob(".vcscore-materializing-*"))
    assert not fresh.recover_materialization(mode="repair").run_present


def test_intent_after_first_write_blocks_repair_even_if_missing(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    mg = _selected(tmp_path)
    try:
        _stop_on_first_file(mg, after=True)
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    draft = tmp_path / "draft"
    draft.write_bytes(b"preserved")
    _git(tmp_path, "add", "-N", "draft")
    draft.unlink()
    fresh = _open(tmp_path, activate=False)
    index = tmp_path / ".git/index"
    original = index.read_bytes()
    with pytest.raises((InvalidRepositoryStateError, RuntimeError), match="git-intent-to-add"):
        fresh.recover_materialization(mode="repair")
    assert index.read_bytes() == original
    assert (tmp_path / "delete.txt").read_bytes() == b"old\n"
    before = (tmp_path / "change.txt").stat()
    _git(tmp_path, "rm", "-f", "--cached", "draft")
    fresh.recover_materialization(mode="repair")
    assert (tmp_path / "change.txt").stat() == before
    assert not (tmp_path / "delete.txt").exists()


@pytest.mark.parametrize("mode", [0o664, 0o1755])
def test_admission_rejects_unsupported_permissions(tmp_path: Path, mode: int) -> None:
    path = tmp_path / "unsupported"
    path.write_bytes(b"untouched")
    path.chmod(mode)
    with pytest.raises(ValueError, match="unsupported permissions"):
        workspace_materialization_module.ExternalWorkspace(tmp_path).preflight_adoption("worktree")
    assert stat.S_IMODE(path.stat().st_mode) == mode


def test_restrictive_creation_policy_survives_retry(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    old_mask = os.umask(0o077)
    try:
        _stop_on_first_file(mg, after=True)
    finally:
        os.umask(old_mask)
        mg.deactivate(warn_on_open_scopes=False)
    fresh = _open(tmp_path, activate=False)
    fresh.recover_materialization(mode="repair")
    assert stat.S_IMODE((tmp_path / "tool.sh").stat().st_mode) == 0o700
    assert fresh.plan_push().total_operations == 0


@pytest.mark.parametrize("same", [True, False])
def test_ignored_alias_never_matches_an_exact_target(tmp_path: Path, same: bool) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("[Dd]ata\n")
    (tmp_path / "Data").write_text("same" if same else "different")
    alias = (tmp_path / "data").exists()
    _adopt(tmp_path)
    mg = _open(tmp_path)
    try:
        writer = mg.fork(mg.ground, "alias", hints={"isolated": True})
        mg.exec("filesystem", "write", scope=writer, path="data", content=b"same")
        mg.seal(writer)
        mg.select_retained_output(writer.name, parent=mg.ground)
        if alias:
            with pytest.raises(InvalidRepositoryStateError, match="ambiguous"):
                mg.push()
        else:
            mg.push()
            assert (tmp_path / "data").read_text() == "same"
        assert (tmp_path / "Data").read_text() == ("same" if same else "different")
    finally:
        mg.deactivate(warn_on_open_scopes=False)


def test_directory_relative_staging_near_path_limit(tmp_path: Path) -> None:
    module = workspace_materialization_module
    prefix = tmp_path
    # The destination fits in a full path. The staging name in its directory would not.
    limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    while (remaining := limit - len(os.fsencode(prefix)) - 16) > 0:
        prefix /= "d" * min(220, remaining)
    prefix.mkdir(parents=True)
    target = prefix / "item"
    assert len(os.fsencode(target)) < limit
    assert len(os.fsencode(prefix / (".vcscore-materializing-" + "0" * 32))) > limit
    target.write_bytes(b"before")
    name = target.relative_to(tmp_path).as_posix()
    original = module.physical.observe(tmp_path, name)
    module.Staging(None, "test").write(tmp_path, original, b"after", 0o600)
    assert target.read_bytes() == b"after"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert [entry.name for entry in prefix.iterdir()] == ["item"]
    too_long = module.physical.observe(tmp_path, "x" * (os.pathconf(tmp_path, "PC_NAME_MAX") + 1))
    assert too_long.is_unsupported
    assert "limit" in (too_long.detail or "")


def test_restore_renders_whole_verified_target_and_refuses_hidden_drift(tmp_path: Path) -> None:
    module = workspace_materialization_module
    source = tmp_path / "source"
    destination = tmp_path / "restored"
    source.mkdir()
    (source / "private").write_bytes(b"save")
    (source / "private").chmod(0o600)
    (source / "executable").write_bytes(b"save")
    (source / "executable").chmod(0o700)
    (source / ".gitignore").write_text("hidden\n")
    _adopt(source)
    owner = _open(source, activate=False)
    frozen = module.plan_workspace_input(
        owner.store, owner._selected_workspace_tree(), restore_attachment_id="att-" + "1" * 32
    )
    assert not frozen.changes()
    module.preflight_restore(destination, frozen)
    state = frozen.retain(run_id="123456abcdef")
    frozen = module.restore_workspace_input(owner.store._repo, state)
    run = frozen.staging().directory
    assert run is not None
    run.mkdir(parents=True)
    destination.mkdir()
    _git(destination, "init", "-q", "--template=")
    frozen.prepare_attempts(run, destination)
    module.render_restore(destination, frozen, run_directory=run)
    before = (destination / "private").stat()
    assert stat.S_IMODE(before.st_mode) == 0o600
    assert stat.S_IMODE((destination / "executable").stat().st_mode) == 0o700
    module.render_restore(destination, frozen, run_directory=run)
    assert (destination / "private").stat().st_ino == before.st_ino
    (destination / "hidden").write_text("preserve")
    with pytest.raises(InvalidRepositoryStateError, match="Unexpected restore occupant"):
        module.complete_workspace(owner.store._repo, state, destination)
    assert (destination / "hidden").read_text() == "preserve"
    (destination / "hidden").unlink()
    module.complete_workspace(owner.store._repo, state, destination)
    assert module.checkpoint_published(owner.store._repo, state)


@pytest.mark.parametrize("after_scalar", [False, True])
@pytest.mark.parametrize("mode", ["verify", "repair"])
def test_reversion_after_checkpoint_never_restores_file_write_authority(
    tmp_path: Path,
    after_scalar: bool,
    mode: str,
) -> None:
    owner = _open(tmp_path)
    path = tmp_path / "A"
    try:
        owner.exec("filesystem", "write", scope=owner.ground, path="A", content=b"original")
        owner.push()
        owner.exec("filesystem", "write", scope=owner.ground, path="A", content=b"target")
        advance = Store._advance_materialized_to

        def stop(store: Store, target_oid: str, *, expected_baseline_oid: str) -> None:
            if after_scalar:
                advance(store, target_oid, expected_baseline_oid=expected_baseline_oid)
            raise OSError("interrupt scalar publication")

        with patch.object(Store, "_advance_materialized_to", stop), pytest.raises(OSError, match="interrupt scalar"):
            owner.push()
        run = read_materialization_run(owner.store.repo_path)
        assert run is not None
        assert run.phase == "effects_attempted"
        assert run.scalar_baseline_oid != run.scalar_target_oid
        checkpoint = run.unit_state[run.planned_unit_ids[0]]["checkpoint_oid"]
        assert read_checkpoint(owner.store._repo)[0] == checkpoint
    finally:
        owner.deactivate(warn_on_open_scopes=False)
    assert path.read_bytes() == b"target"
    path.write_bytes(b"original")
    original = path.stat()
    inspection = _open(tmp_path, activate=False)._materialization.inspect_interrupted_push()
    assert inspection is not None
    assert inspection.recovery["checkpoint_published"] is True
    assert inspection.recovery["scalar_published"] is after_scalar
    assert inspection.recovery["verdict"] == ("satisfied" if after_scalar else "blocked")
    assert "drift" in inspection.recovery["diagnostic"]
    assert inspection.physical_writes == 0
    assert inspection.checkout[0].action == "completed"
    for attempt in range(2):
        fresh = _open(tmp_path, activate=False)
        if after_scalar:
            result = fresh.recover_materialization(mode=mode)
            assert result.cleared_run == (attempt == 0)
            assert read_materialization_run(fresh.store.repo_path) is None
            assert str(fresh.store._repo.references[Store.MAT_REF].target) == run.scalar_target_oid
        else:
            with pytest.raises(InvalidRepositoryStateError, match=r"completed write|incomplete"):
                fresh.recover_materialization(mode=mode)
            assert read_materialization_run(fresh.store.repo_path) == run
            assert str(fresh.store._repo.references[Store.MAT_REF].target) == run.scalar_baseline_oid
        assert path.read_bytes() == b"original"
        assert path.stat().st_ino == original.st_ino
        assert path.stat().st_mtime_ns == original.st_mtime_ns
        assert read_checkpoint(fresh.store._repo)[0] == checkpoint
    if not after_scalar:
        path.write_bytes(b"target")
        resumed = _open(tmp_path, activate=False)
        assert resumed.recover_materialization(mode=mode).cleared_run
        assert resumed.push().total_operations == 0


def test_missing_file_evidence_never_authorizes_replay(tmp_path: Path) -> None:
    mg = _selected(tmp_path)
    try:
        _stop_on_first_file(mg, after=True)
        run = read_materialization_run(mg.store.repo_path)
        assert run is not None
    finally:
        mg.deactivate(warn_on_open_scopes=False)
    attempts = (tmp_path / ".vcscore/materialization-runs" / run.run_id).glob("file-*.json")
    (written,) = (record for record in attempts if json.loads(record.read_text())["path"] == "change.txt")
    written.unlink()
    (tmp_path / "change.txt").write_bytes(b"old\n")
    before = _files(tmp_path)
    fresh = _open(tmp_path, activate=False)
    with pytest.raises(InvalidRepositoryStateError, match="Missing file-attempt evidence"):
        fresh.recover_materialization(mode="repair")
    assert _files(tmp_path) == before
    assert read_materialization_run(fresh.store.repo_path) == run


def test_intent_replacing_a_tracked_empty_file_still_blocks(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "empty").touch()
    _git(tmp_path, "add", "empty")
    _git(tmp_path, "commit", "-qm", "empty tracked file")
    _git(tmp_path, "rm", "--cached", "empty")
    _git(tmp_path, "add", "-N", "empty")
    external = workspace_materialization_module.ExternalWorkspace(tmp_path)
    assert [(item.path, item.reason) for item in external.git_index_blockers()] == [("empty", "git-intent-to-add")]
