# under-test: vcs_core._publication_ownership
"""Publication discovery and cleanup coordinate with actual competing writers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from vcs_core import WORLD_TRANSITION_SCHEMA, InvalidRepositoryStateError, WorldSnapshot
from vcs_core._publication_ownership import GUARD_NAME, publication_writer_fds
from vcs_core.testing import DEFAULT_GROUND_REF, OperationFinalBuilder, WorldStorageManager


def manager(root):
    return WorldStorageManager.open_or_init(root, world_store_id="ownership-test", stores=())


def open_operation(m, name):
    m.open_operation_journal(
        operation_id=name, operation_kind="test", target_ref=DEFAULT_GROUND_REF, input_world_oid=None
    )


def child(root, action):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from vcs_core import InvalidRepositoryStateError
from vcs_core.testing import WorldStorageManager, DEFAULT_GROUND_REF
m = WorldStorageManager.open_existing(sys.argv[1], world_store_id='ownership-test', stores=())
try:
    if sys.argv[2] == 'open':
        m.open_operation_journal(operation_id='concurrent', operation_kind='test',
                                 target_ref=DEFAULT_GROUND_REF, input_world_oid=None)
    else:
        m.rebuild_active_lease_index()
except InvalidRepositoryStateError as exc:
    assert 'writer is active' in str(exc), str(exc)
    print('blocked')
else:
    print('completed')
""",
            str(root),
            action,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return result.stdout.strip()


def test_lease_rebuild_cannot_remove_pending_protection(tmp_path, monkeypatch):
    m = manager(tmp_path)
    prepared = OperationFinalBuilder("lease").build_prepared(
        operation_kind="test",
        target_ref=DEFAULT_GROUND_REF,
        input_world_oid=None,
        snapshot=WorldSnapshot(()),
        transition={"schema": WORLD_TRANSITION_SCHEMA, "operation_id": "lease", "parent_worlds": []},
        parents=(),
    )
    oid = m.create_world_from_prepared(prepared)
    plan = m.build_root_publication_plan(ref=DEFAULT_GROUND_REF, world_oid=oid)
    original = m._pubret._record_lease_index
    observed = []

    def create_after_rebuild(*args, **kwargs):
        result = original(*args, **kwargs)
        observed.append(child(tmp_path, "rebuild"))
        return result

    monkeypatch.setattr(m._pubret, "_record_lease_index", create_after_rebuild)
    m.prepare_publication(plan)
    assert observed
    assert set(observed) == {"blocked"}
    assert child(tmp_path, "rebuild") == "completed"
    assert oid in m._protected_retention(()).world_oids


def test_nested_managers_share_only_current_thread_ownership(tmp_path):
    m = manager(tmp_path)
    reopened = manager(tmp_path)
    with m._publication_ownership.hold():
        fds = publication_writer_fds()
        with reopened._publication_ownership.hold():
            assert publication_writer_fds() == fds
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            pytest.raises(InvalidRepositoryStateError, match="writer is active"),
        ):
            pool.submit(open_operation, reopened, "thread").result(timeout=10)
        assert child(tmp_path, "open") == "blocked"
    assert not publication_writer_fds()
    assert child(tmp_path, "open") == "completed"


@pytest.mark.parametrize("schema", ["v1", "v2"])
def test_old_or_missing_ownership_state_refuses_without_repair(tmp_path, schema):
    manager(tmp_path)
    guard = tmp_path / GUARD_NAME
    guard.unlink()
    with pytest.raises(InvalidRepositoryStateError, match="ownership inode unavailable"):
        manager(tmp_path)
    assert not guard.exists()
    config = tmp_path / "world-stores.json"
    record = json.loads(config.read_text())
    record["schema"] = f"vcscore/world-storage-installation/{schema}"
    config.write_text(json.dumps(record))
    with pytest.raises(InvalidRepositoryStateError, match="unsupported world storage installation schema"):
        manager(tmp_path)
    assert not guard.exists()


def test_child_inherits_live_descriptor_and_guard_inode_is_preserved(tmp_path):
    m = manager(tmp_path)
    guard = tmp_path / GUARD_NAME
    inode = guard.stat().st_ino
    with m._publication_ownership.hold():
        fds = publication_writer_fds()
        assert len(fds) == 1
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import os,sys; assert os.fstat(int(sys.argv[1])).st_ino == int(sys.argv[2])",
                str(fds[0]),
                str(inode),
            ],
            pass_fds=fds,
            check=True,
            timeout=10,
        )
    assert guard.stat().st_ino == inode


@pytest.mark.parametrize("action", ["open", "cleanup"])
def test_real_git_writer_retains_ownership_after_coordinator_death(tmp_path, action):
    """Pause Git's prepared transaction, kill its host, and reopen from another process."""
    import signal
    import time
    from contextlib import suppress

    m = manager(tmp_path)
    if action == "cleanup":
        prepared = OperationFinalBuilder("cleanup").build_prepared(
            operation_kind="test",
            target_ref=DEFAULT_GROUND_REF,
            input_world_oid=None,
            snapshot=WorldSnapshot(()),
            parents=(),
            transition={"schema": WORLD_TRANSITION_SCHEMA, "operation_id": "cleanup", "parent_worlds": []},
        )
        oid = m.create_world_from_prepared(prepared)
        publication = m.prepare_publication(m.build_root_publication_plan(ref=DEFAULT_GROUND_REF, world_oid=oid))
        assert m.advance_publication(publication)
    ready = tmp_path / "git-ready"
    release = tmp_path / "git-release"
    os.mkfifo(release)
    channel = os.open(release, os.O_RDWR | os.O_NONBLOCK)
    hook = m.world_store.repo.path + "hooks/reference-transaction"
    from pathlib import Path

    hook_path = Path(hook)
    hook_path.parent.mkdir(exist_ok=True)
    # Paths come from pytest's owned disposable root; use environment rather than shell interpolation.
    hook_path.write_text(
        '#!/bin/sh\nif [ "$1" = prepared ]; then\n  touch "$OWNER_READY"\n  read token < "$OWNER_RELEASE"\nfi\n'
    )
    hook_path.chmod(0o700)
    env = dict(os.environ, OWNER_READY=str(ready), OWNER_RELEASE=str(release))
    worker = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import sys
from vcs_core.testing import WorldStorageManager, DEFAULT_GROUND_REF
m = WorldStorageManager.open_existing(sys.argv[1], world_store_id='ownership-test', stores=())
if sys.argv[2] == 'open':
    m.open_operation_journal(operation_id='survivor', operation_kind='test',
                            target_ref=DEFAULT_GROUND_REF, input_world_oid=None)
else:
    m.cleanup_stale_publication_leases()
""",
            str(tmp_path),
            action,
        ],
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and worker.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "Git did not reach its prepared transaction"
        worker.kill()
        worker.wait(timeout=10)
        with pytest.raises(InvalidRepositoryStateError, match="writer is active"):
            m.rebuild_active_lease_index()
        os.write(channel, b"release\n")
        deadline = time.monotonic() + 10
        while True:
            try:
                with m._publication_ownership.hold():
                    break
            except InvalidRepositoryStateError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        if action == "open":
            assert {item.operation_id for item in m.list_operation_journals(family="open")} == {"survivor"}
        else:
            assert not m._active_publication_lease_targets()
    finally:
        with suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        worker.wait(timeout=10)
        os.close(channel)


def test_interrupted_owner_releases_thread_state_and_process_exclusion(tmp_path):
    m = manager(tmp_path)
    with pytest.raises(KeyboardInterrupt), m._publication_ownership.hold():
        raise KeyboardInterrupt
    assert publication_writer_fds() == ()
    assert child(tmp_path, "open") == "completed"
