# under-test: vcs_core._workspace_authority_pins
"""Exercise publication handoffs only in isolated repositories owned by these tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest
import vcs_core.vcscore as engine
from vcs_core import EffectRecord, InvalidRepositoryStateError
from vcs_core import _workspace_authority_pins as pins
from vcs_core.store import GROUND_REF
from vcs_core.testing import (
    DEFAULT_WORKSPACE_STORE_ID,
    WorkspaceSubstrateAdapter,
    pending_workspace_authority_path,
    pending_workspace_authority_records,
    world_pin_ref,
)
from vcs_core.vcscore import VcsCore

OP = "wv_prepared"
REL = Path(".vcscore/world-vectors/substrates/workspace.git")
NEW = "src/data/Q"
SENTINEL = 73


def _prepare(core: VcsCore) -> None:
    core._select_workspace_state_from_store_required(
        scope=core.ground,
        operation_id=OP,
        source_operation_id="op_prepared",
        driver_command="overlay-merge",
        workspace_effect_overlay=True,
        effects=(
            EffectRecord(
                effect_type="write",
                metadata={},
                workspace_changes=((NEW, b"Q", 0o100755), ("borrowed", b"lender-only", 0o100644)),
            ),
        ),
    )


def _stop_after(owner: object, name: str):
    original = getattr(owner, name)

    def stop(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(SENTINEL)

    return patch.object(owner, name, stop)


def _stop_at(mode: str) -> None:
    """Terminate only this test's child, with no runtime exception unwinding."""
    root = Path.cwd()
    if not root.name.startswith("pending-interrupt-") or not (root.parent / (root.name + ".owned")).is_file():
        raise SystemExit("This fault helper requires an isolated pytest fixture.")
    if mode.startswith("retry-") != (root / ".vcscore").exists():
        raise SystemExit("Unexpected repository state for fault helper.")
    core = VcsCore(str(root))
    core.activate()
    if mode.startswith("retry-"):
        # Stop in the successor's handoff from the first candidate.
        with _stop_after(
            pins if mode == "retry-pin" else engine,
            "protect" if mode == "retry-pin" else "write_pending_workspace_authority",
        ):
            core.recover_workspace_authority()
    else:
        assert core.store.resolve_to_commit(GROUND_REF) is not None
        core.store._repo.create_blob(b"lender-only")  # deliberately unreachable in its lender
        owner, name = {
            "created": (core, "_workspace_state_payload_for_selection"),
            "protected": (pins, "protect"),
            "pending": (engine, "write_pending_workspace_authority"),
            "candidate": (WorkspaceSubstrateAdapter, "create_overlay_merge_candidate"),
            "prepared": (core._world_storage(), "record_operation_prepared"),
            "finalized": (core._world_storage(), "record_operation_finalized"),
            "committed": (core._world_storage(), "record_operation_world_committed"),
            "intent": (core._world_storage(), "record_operation_publishing"),
            "advanced": (core._world_storage(), "advance_publication"),
            "published": (core, "_select_workspace_state_from_store"),
            "verified": (pins, "require_published"),
            "cleared": (engine, "clear_pending_workspace_authority"),
            "released": (pins, "release"),
        }[mode]
        with _stop_after(owner, name):
            _prepare(core)
    raise AssertionError(f"did not interrupt at {mode}")


def _crash(root: Path, mode: str) -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(Path(__file__).resolve()), mode],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == SENTINEL, result.stderr


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _recover(root: Path) -> str:
    proc = subprocess.run(
        [sys.executable, "-I", "-c", "from vcs_core.cli import main; main()", "recover-workspace-authority"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _visible(repo: Path) -> set[str]:
    return {line.split()[0] for line in _git(repo, "rev-list", "--objects", "--all").splitlines()}


@pytest.mark.parametrize(
    ("stop", "cleanup"),
    [
        ("created", "none"),
        ("protected", "none"),
        ("pending", "normal"),
        ("pending", "aged"),
        ("pending", "immediate"),
        ("candidate", "immediate"),
        ("retry-pin", "immediate"),
        ("retry-json", "immediate"),
        ("prepared", "immediate"),
        ("finalized", "immediate"),
        ("committed", "immediate"),
        ("intent", "immediate"),
        ("advanced", "immediate"),
        ("published", "immediate"),
        ("verified", "immediate"),
        ("cleared", "immediate"),
        ("released", "immediate"),
    ],
)
def test_restart_preserves_exact_tree_and_releases_only_after_verified_handoff(
    tmp_path: Path, stop: str, cleanup: str
) -> None:
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_INDEX_FILE"):
        if name in os.environ:
            pytest.fail(f"Unset {name} before testing Git maintenance")
    root = Path(tempfile.mkdtemp(prefix="pending-interrupt-", dir=tmp_path))
    (tmp_path / (root.name + ".owned")).touch()
    (root / "ordinary").write_bytes(b"preserved")
    if stop.startswith("retry-"):
        _crash(root, "candidate")
    _crash(root, stop)
    repo = root / REL
    scalar = root / ".vcscore"
    pin = pins.pin_ref(OP)
    if stop == "created":
        assert pin not in _git(repo, "show-ref")
        assert _recover(root) == "No pending workspace authority."
        assert not pending_workspace_authority_path(scalar, OP).exists()
        assert not _git(scalar / "world-vectors/worlds.git", "for-each-ref", GROUND_REF)
        return
    assert (pin in _git(repo, "show-ref")) == (stop != "released")
    if stop == "released":
        world = _git(scalar / "world-vectors/worlds.git", "rev-parse", GROUND_REF)
        ref = world_pin_ref("store_world_main", world, "workspace")
        tree = _git(repo, "rev-parse", f"{ref}:workspace")
    else:
        tree = _git(repo, "rev-parse", f"{pin}^{{tree}}")
    objects = {tree}
    objects.update(row.split()[2] for row in _git(repo, "ls-tree", "-rt", tree).splitlines())
    assert len(objects) == 5
    assert objects <= _visible(repo)
    assert not objects.intersection(_visible(scalar))
    assert _git(repo, "ls-tree", tree, NEW).startswith("100755 blob")
    worlds = scalar / "world-vectors/worlds.git"
    promised = None
    if stop in {"committed", "intent"}:
        journal_ref = _git(worlds, "for-each-ref", "--format=%(refname)", "refs/vcscore/ops")
        committed = journal_ref if stop == "committed" else f"{journal_ref}^1"
        promised = _git(worlds, "rev-parse", f"{committed}^2")
        assert promised in _visible(worlds)
        assert not _git(worlds, "for-each-ref", GROUND_REF)
    # Only the exited child used these three fresh stores. Never run GC against
    # the source checkout, a shared object store, or concurrently with a writer.
    for store in (repo, scalar, worlds):
        assert store.resolve().is_relative_to(root.resolve())
        if cleanup == "aged":
            timestamp = time.time() - 45 * 86400
            for oid in objects:
                loose = store / "objects" / oid[:2] / oid[2:]
                if loose.exists():
                    assert loose.stat().st_nlink == 1
                    assert loose.resolve().is_relative_to(root.resolve())
                    os.utime(loose, (timestamp, timestamp))
        if cleanup != "none":
            _git(store, "gc", *(["--prune=now"] if cleanup == "immediate" else []))
    assert objects <= _visible(repo)
    assert _git(repo, "show", f"{tree}:borrowed") == "lender-only"
    response = _recover(root)
    if stop == "released":
        assert response == "No pending workspace authority."
    else:
        assert "Recovered 1" in response
        assert OP in response
    assert not pending_workspace_authority_path(scalar, OP).exists()
    assert pins.PIN_PREFIX not in _git(repo, "show-ref")
    world = _git(worlds, "rev-parse", GROUND_REF)
    if promised is not None:
        assert promised == world
    assert _git(worlds, "rev-list", "--count", GROUND_REF) == "1"
    ref = world_pin_ref("store_world_main", world, "workspace")
    assert _git(repo, "rev-parse", f"{ref}:workspace") == tree
    assert _recover(root) == "No pending workspace authority."
    assert _git(worlds, "rev-parse", GROUND_REF) == world
    _git(repo, "gc", "--prune=now")
    assert objects <= _visible(repo)
    assert _git(repo, "show", f"{tree}:{NEW}") == "Q"
    assert (root / "ordinary").read_bytes() == b"preserved"
    assert not (root / NEW).exists()


@pytest.mark.parametrize(
    "drift",
    [
        "expected_input_world_oid",
        "scalar_source_commit",
        "scope_ref",
        "scope_instance_id",
        "scope_world_id",
        "workspace_output_binding",
        "workspace_store_id",
        "workspace_resource_id",
        "workspace_tree_oid",
        "retry_count",
        "missing-pin",
        "wrong-pin",
        "missing-subtree",
        "missing-blob",
        "moved-scalar",
        "moved-world",
        "published-missing-subtree",
        "published-moved-scalar",
        "published-retention",
        "published-wrong-pin",
    ],
)
def test_refuses_drift_without_consuming_pending_or_moving_authority(tmp_path: Path, drift: str) -> None:
    scalar = tmp_path / ".vcscore"
    repo = tmp_path / REL
    worlds = scalar / "world-vectors/worlds.git"
    path = pending_workspace_authority_path(scalar, OP)
    published = drift.startswith("published-")
    with VcsCore(str(tmp_path)) as core:
        core._select_workspace_state_from_store_required(
            scope=core.ground, operation_id="base", source_operation_id="seed", driver_command="scan"
        )
        stop = "_finish_workspace_authority" if published else "_select_workspace_state_from_store"
        with patch.object(core, stop, side_effect=RuntimeError("stop")), pytest.raises(RuntimeError, match="stop"):
            _prepare(core)
        (record,) = pending_workspace_authority_records(scalar)
        tree = record.workspace_tree_oid
        assert tree
        if drift.endswith("moved-scalar"):
            core.store._emit_effect(core.ground, "changed", {})
        elif drift == "moved-world":
            _git(worlds, "update-ref", "-d", GROUND_REF)
        elif drift == "published-retention":
            world = _git(worlds, "rev-parse", GROUND_REF)
            _git(repo, "update-ref", "-d", world_pin_ref("store_world_main", world, "workspace"))
        elif drift == "missing-pin":
            _git(repo, "update-ref", "-d", pins.pin_ref(OP))
        elif drift.endswith("wrong-pin"):
            _git(repo, "update-ref", pins.pin_ref(OP), tree)
        elif drift.endswith(("missing-subtree", "missing-blob")):
            target = "src/data" if drift.endswith("subtree") else NEW
            oid = _git(repo, "rev-parse", f"{tree}:{target}")
            obj = repo / "objects" / oid[:2] / oid[2:]
            assert obj.resolve().is_relative_to(tmp_path.resolve())
            obj.rename(tmp_path / "held")
        else:
            data = json.loads(path.read_text())
            assert drift in data
            data[drift] = 1 if drift == "retry_count" else "1" * 40
            path.write_text(json.dumps(data))

    contents = path.read_bytes()
    refs = [_git(store, "show-ref") for store in (scalar, repo, worlds)]
    reopened = VcsCore(str(tmp_path))
    with pytest.raises(InvalidRepositoryStateError):
        reopened.recover_workspace_authority()
    assert path.read_bytes() == contents
    assert [_git(store, "show-ref") for store in (scalar, repo, worlds)] == refs


def test_quiescence_and_unexplained_protection_block_without_removing_it(tmp_path: Path) -> None:
    with VcsCore(str(tmp_path)) as core:
        repo = core._world_storage().store(DEFAULT_WORKSPACE_STORE_ID).repo
        indicator = Path(repo.path) / "gc.pid"
        indicator.write_text("maintenance")
        with pytest.raises(InvalidRepositoryStateError, match="Git maintenance"):
            _prepare(core)
        assert not core.list_workspace_authority_pending()
        assert pins.pin_ref(OP) not in repo.references
        indicator.unlink()
        oid = repo.create_blob(b"unexplained")
        repo.create_reference(pins.pin_ref(OP), oid)
        with pytest.raises(InvalidRepositoryStateError, match="inspection"):
            core._reconcile_workspace_authority_pins()
        assert repo.references[pins.pin_ref(OP)].target == oid
        assert not core.list_workspace_authority_pending()


def test_release_is_conditional_on_the_verified_ref(tmp_path: Path) -> None:
    with VcsCore(str(tmp_path)) as core:
        repo = core._world_storage().store(DEFAULT_WORKSPACE_STORE_ID).repo
        with (
            patch.object(core, "_select_workspace_state_from_store", side_effect=RuntimeError("stop")),
            pytest.raises(RuntimeError, match="stop"),
        ):
            _prepare(core)
        (record,) = pending_workspace_authority_records(core._repo_path)
        prior = pins.require_pin(repo, record)
        unrelated = repo.create_blob(b"another operation")
        repo.references[pins.pin_ref(OP)].set_target(unrelated)
        with pytest.raises(InvalidRepositoryStateError, match="Cannot update workspace protection"):
            pins.release(repo, record, prior)
        assert repo.references[pins.pin_ref(OP)].target == unrelated


if __name__ == "__main__":
    _stop_at(sys.argv[1])
