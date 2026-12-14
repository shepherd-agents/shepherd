# under-test: vcs_core._shared_runtime_cache
"""Cache hits retain the backing-store and materialized-tree corruption contracts."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
import warnings
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import pygit2
import pytest
import vcs_core._shared_runtime_cache as cache
from vcs_core._shared_runtime_cache import lease_shared_runtime
from vcs_core.file_images import FileImageManifest, capture_file_image
from vcs_core.runtime_api import VcsCore
from vcs_core.testing import store_file_image_fixture

if TYPE_CHECKING:
    from collections.abc import Callable


@pytest.fixture
def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "source"
    (source / "runtime").mkdir(parents=True)
    (source / "runtime" / "python").write_bytes(b"fixed-interpreter")
    image = capture_file_image(source)
    workspace = tmp_path / "workspace"
    (citation,) = store_file_image_fixture(workspace, (image,))
    core = VcsCore(str(workspace), substrates=[])
    directory = tmp_path / "cache"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr("vcs_core._shared_runtime_cache._cache_directory", lambda: directory)
    return core._world_storage(), citation, image.manifest


def test_cache_acquisition_rechecks_tree_and_rebuilds_corruption(stored) -> None:
    manager, citation, manifest = stored
    primed: list[Path] = []

    def prime(root: Path) -> None:
        primed.append(root)

    with lease_shared_runtime(manager, citation, manifest, prime=prime) as held:
        root = held.root
        first = root
        assert (root / "runtime/python").read_bytes() == b"fixed-interpreter"
    with lease_shared_runtime(manager, citation, manifest, prime=prime) as held:
        root = held.root
        assert root == first
    assert len(primed) == 1
    (first / "runtime/python").chmod(0o644)
    (first / "runtime/python").write_bytes(b"corrupt")
    with lease_shared_runtime(manager, citation, manifest, prime=prime) as held:
        root = held.root
        assert root == first
        assert (root / "runtime/python").read_bytes() == b"fixed-interpreter"
    assert len(primed) == 2
    marker = first.parent / (first.name + ".primed.json")
    marker_bytes = marker.read_bytes()
    marker.unlink()
    forged = first.parent / "forged-marker"
    forged.write_bytes(marker_bytes)
    marker.symlink_to(forged)
    with lease_shared_runtime(manager, citation, manifest, prime=prime):
        pass
    assert len(primed) == 3
    assert not marker.is_symlink()


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("cleanup_kind", [OSError, KeyboardInterrupt, SystemExit])
def test_interrupted_lease_attempts_close_after_unlock_failure(stored, monkeypatch, kind, cleanup_kind) -> None:
    manager, citation, manifest = stored
    primary = kind("launch interrupted")
    secondary = cleanup_kind("unlock failed")
    flock = cache.fcntl.flock
    descriptor = None

    def unlock(fd, mode):
        if fd == descriptor and mode == fcntl.LOCK_UN:
            raise secondary
        return flock(fd, mode)

    with monkeypatch.context() as fault:
        fault.setattr(cache.fcntl, "flock", unlock)
        with (
            pytest.raises(kind) as caught,
            lease_shared_runtime(manager, citation, manifest, prime=lambda _: None) as held,
        ):
            descriptor = held.lock_fd
            raise primary
    assert caught.value is primary
    assert primary._vcscore_runtime_lease_cleanup["state"] == "released"
    assert primary._vcscore_runtime_lease_cleanup["secondary_errors"][0]["type"] == cleanup_kind.__name__
    with pytest.raises(OSError):
        os.fstat(descriptor)
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _: None):
        pass


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_interrupted_lease_close_failure_keeps_live_retry_owner(stored, monkeypatch, kind) -> None:
    manager, citation, manifest = stored
    primary = kind("launch interrupted")
    close = cache.os.close
    descriptor = None

    def failed_close(fd):
        if fd == descriptor:
            raise OSError("descriptor close failed")
        close(fd)

    try:
        with monkeypatch.context() as fault:
            fault.setattr(cache.os, "close", failed_close)
            with (
                pytest.raises(kind) as caught,
                lease_shared_runtime(manager, citation, manifest, prime=lambda _: None) as held,
            ):
                descriptor = held.lock_fd
                raise primary
        assert caught.value is primary
        assert primary._vcscore_runtime_lease_cleanup["state"] == "cleanup_pending"
        owner = primary._vcscore_interrupted_runtime_lease
        assert owner.fd == descriptor
        os.fstat(descriptor)
        with pytest.raises(RuntimeError, match="ambiguous"):
            owner.close()
        os.fstat(descriptor)
    finally:
        if descriptor is not None:
            with suppress(OSError):
                close(descriptor)


def _workspace(manager, citation) -> str:
    repo = Path(manager.store(citation.store_id).repo_path)
    return str(next(parent.parent for parent in repo.parents if parent.name == ".vcscore"))


def _corrupt_backing_blob(manager, citation, manifest) -> None:
    store = manager.store(citation.store_id)
    sha = next(entry["sha256"] for entry in manifest.entries() if entry["kind"] == "file")
    oid = str(store.repo[pygit2.Oid(hex=citation.head)].tree["data/blobs/" + sha].id)
    loose = Path(store.repo_path) / "objects" / oid[:2] / oid[2:]
    loose.chmod(0o600)
    loose.write_bytes(b"corrupt loose object")


def test_backing_git_is_verify_only_per_store_and_consumed_on_rebuild(stored) -> None:
    """D6: a hit reuses the store's verdict; a fresh store or any rebuild re-reads every object."""
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        root = held.root
    _corrupt_backing_blob(manager, citation, manifest)
    # Accepted consequence: the same store instance does not re-walk objects on a hit.
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"
    fresh = VcsCore(_workspace(manager, citation), substrates=[])._world_storage()
    with (
        pytest.raises((pygit2.GitError, KeyError, ValueError)),
        lease_shared_runtime(fresh, citation, manifest, prime=lambda _root: None),
    ):
        pytest.fail("a fresh store admitted corrupt backing Git")
    # A rebuild consumes backing bytes and never uses the verdict.
    (root / "runtime/python").chmod(0o644)
    (root / "runtime/python").write_bytes(b"corrupt")
    with (
        pytest.raises((pygit2.GitError, KeyError, ValueError)),
        lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None),
    ):
        pytest.fail("a rebuild admitted corrupt backing Git")


def test_manifest_bytes_are_compared_on_every_acquisition(stored, monkeypatch) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
        pass
    monkeypatch.setattr(cache, "read_manifest", lambda _manager, _image: FileImageManifest(b'{"entries":[]}'))
    with pytest.raises(ValueError), lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
        pytest.fail("a changed backing manifest admitted a verified generation")


def test_restrictive_umask_preserves_exact_frozen_runtime_root(stored) -> None:
    """0755 image directories must freeze to 0555 even under a private process mask."""
    manager, citation, manifest = stored
    primed = []
    previous = os.umask(0o077)
    try:
        for _ in range(2):
            with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
                assert held.root.parent.stat().st_mode & 0o777 == 0o700
                assert held.root.stat().st_mode & 0o777 == 0o555
                assert (held.root / "runtime").stat().st_mode & 0o777 == 0o555
                assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"
    finally:
        os.umask(previous)
    assert len(primed) == 1


def test_cached_tree_is_owner_read_only(stored) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        for path in (held.root, held.root / "runtime", held.root / "runtime/python"):
            assert path.stat().st_mode & 0o222 == 0, path
        with pytest.raises(PermissionError):
            (held.root / "runtime/python").write_bytes(b"host overwrite")
        with pytest.raises(PermissionError):
            (held.root / "runtime/new").write_bytes(b"host addition")


def test_warm_acquisitions_hash_the_tree_once_per_process(stored, monkeypatch) -> None:
    manager, citation, manifest = stored
    hashed: list[Path] = []
    inventory = cache.image_inventory

    def counted(root: Path):
        hashed.append(root)
        return inventory(root)

    monkeypatch.setattr(cache, "image_inventory", counted)
    primed: list[Path] = []
    for _ in range(3):
        with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
            root = held.root
    # One hash after the build; warm hits in the same process only compare stats.
    assert len(hashed) == 1
    assert len(primed) == 1
    monkeypatch.setattr(cache, "_VERIFIED", set())  # a fresh process
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        assert held.root == root
    assert len(hashed) == 2
    assert len(primed) == 1


def test_metadata_change_with_intact_content_reprimes_without_rebuild(stored) -> None:
    manager, citation, manifest = stored
    primed: list[Path] = []
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        root, inode = held.root, held.root.stat().st_ino
        stats = held.stat_digest
    target = root / "runtime/python"
    target.chmod(target.stat().st_mode)  # same mode, new change time
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        assert held.root.stat().st_ino == inode
        assert held.stat_digest != stats
    assert len(primed) == 2


def test_stat_preserving_corruption_is_found_by_the_next_process(stored, monkeypatch) -> None:
    """The accepted D6 boundary for content altered without any metadata change."""
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        root = held.root
    target = root / "runtime/python"
    mode = target.stat().st_mode
    target.chmod(0o644)
    target.write_bytes(b"fixed-corrupter")  # same size
    target.chmod(mode)
    marker = root.parent / (root.name + ".primed.json")
    forged = cache._stat_digest(root)  # stands in for a change a same-user process cannot make
    marker.chmod(0o600)
    cache._write_marker(marker, root, manifest, forged)
    info = root.stat()
    with cache._VERIFIED_LOCK:
        cache._VERIFIED.add((root.name, info.st_dev, info.st_ino, forged))
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-corrupter"
    monkeypatch.setattr(cache, "_VERIFIED", set())  # a fresh process
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"


def test_lease_check_hashes_on_stat_mismatch_and_refuses_changed_content(stored) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        cache.check_runtime_unchanged(held)
        target = held.root / "runtime/python"
        target.chmod(target.stat().st_mode)  # a change time alone
        cache.check_runtime_unchanged(held)
        target.chmod(0o644)
        target.write_bytes(b"fixed-corrupter")
        target.chmod(0o555)
        with pytest.raises(ValueError, match="changed after lease issuance"):
            cache.check_runtime_unchanged(held)


def test_a_primer_that_changes_content_is_refused(stored) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        root = held.root
    (root.parent / (root.name + ".primed.json")).unlink()

    def rewrite(root: Path) -> None:
        target = root / "runtime/python"
        target.chmod(0o755)
        target.write_bytes(b"fixed-corrupter")
        target.chmod(0o555)

    with (
        pytest.raises(ValueError, match="priming changed"),
        lease_shared_runtime(manager, citation, manifest, prime=rewrite),
    ):
        pytest.fail("a primer that changed content was admitted")


def test_failed_priming_is_retried(stored) -> None:
    manager, citation, manifest = stored
    attempts = 0

    def prime(_root: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("interrupted primer")

    with (
        pytest.raises(RuntimeError, match="interrupted primer"),
        lease_shared_runtime(manager, citation, manifest, prime=prime),
    ):
        pytest.fail("unprimed runtime admitted")
    with lease_shared_runtime(manager, citation, manifest, prime=prime) as held:
        assert held.root.is_dir()
    assert attempts == 2


def test_live_holder_blocks_replacement(stored) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        other = held.root.parent / (held.root.name + ".lock")
        with other.open("rb") as stream, pytest.raises(BlockingIOError):
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    with other.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_warm_holders_overlap_across_processes(stored, tmp_path: Path) -> None:
    manager, citation, manifest = stored
    directory = tmp_path / "cache"
    child = """
import json,sys
from pathlib import Path
from vcs_core.runtime_api import VcsCore, StoredFileImage
from vcs_core.file_images import FileImageManifest
import vcs_core._shared_runtime_cache as cache
workspace,citation,manifest,directory,signal=sys.argv[1:]
cache._cache_directory=lambda:Path(directory)
with cache.lease_shared_runtime(
    VcsCore(workspace,substrates=[])._world_storage(), StoredFileImage.from_json(json.loads(citation)),
    FileImageManifest(manifest.encode()), prime=lambda _root:None, wait_seconds=2,
):
    Path(signal).touch()
"""
    repo = Path(manager.store(citation.store_id).repo_path)
    workspace = str(next(parent.parent for parent in repo.parents if parent.name == ".vcscore"))
    signal = tmp_path / "acquired"
    args = [
        sys.executable,
        "-c",
        child,
        workspace,
        json.dumps(citation.to_json()),
        manifest.canonical_bytes.decode(),
        str(directory),
        str(signal),
    ]
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            output, errors = process.communicate(timeout=4)
            assert process.returncode == 0, (output, errors)
            assert signal.exists(), "a warm acquisition must overlap the first holder"
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def test_waiting_repair_can_be_cancelled(stored) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        target = held.root / "runtime/python"
        target.chmod(0o644)
        target.write_bytes(b"corrupt")
        started = time.monotonic()
        with (
            pytest.raises(InterruptedError, match="cancelled"),
            lease_shared_runtime(
                manager,
                citation,
                manifest,
                prime=lambda _root: None,
                wait_seconds=2,
                cancelled=lambda: time.monotonic() - started > 0.05,
            ),
        ):
            pytest.fail("repair bypassed a live holder")


def test_eight_independent_first_acquisitions_prime_once(stored, tmp_path: Path) -> None:
    manager, citation, manifest = stored
    directory = tmp_path / "cache"
    script = """
import json,sys
from pathlib import Path
from vcs_core.runtime_api import VcsCore, StoredFileImage
from vcs_core.file_images import FileImageManifest
import vcs_core._shared_runtime_cache as cache
workspace, citation, manifest, directory = sys.argv[1:]
cache._cache_directory = lambda: Path(directory)
core = VcsCore(workspace, substrates=[])
image = StoredFileImage.from_json(json.loads(citation))
expected = FileImageManifest(manifest.encode())
def prime(root):
    with (root.parent / 'priming-count').open('a') as stream:
        stream.write('1\\n')
with cache.lease_shared_runtime(core._world_storage(), image, expected, prime=prime) as held:
    assert (held.root/'runtime/python').read_bytes() == b'fixed-interpreter'
"""
    repo = Path(manager.store(citation.store_id).repo_path)
    workspace = str(next(parent.parent for parent in repo.parents if parent.name == ".vcscore"))
    args = [
        sys.executable,
        "-c",
        script,
        workspace,
        json.dumps(citation.to_json()),
        manifest.canonical_bytes.decode(),
        str(directory),
    ]
    children = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(8)]
    for child in children:
        _stdout, stderr = child.communicate(timeout=30)
        assert child.returncode == 0, stderr.decode(errors="replace")
    assert (directory / "priming-count").read_text().splitlines() == ["1"]


def _fake_generation(directory: Path, key: str, used_ns: int) -> Path:
    """An idle, frozen generation with a marker and a lock file stamped at ``used_ns``."""
    root = directory / key
    (root / "runtime").mkdir(parents=True)
    (root / "runtime" / "python").write_bytes(b"old")
    for path in (root / "runtime" / "python", root / "runtime", root):
        path.chmod(path.stat().st_mode & ~0o222)
    marker = directory / (key + ".primed.json")
    marker.write_text("{}")
    marker.chmod(0o600)
    lock = directory / (key + ".lock")
    lock.touch(mode=0o600)
    lock.chmod(0o600)
    os.utime(lock, ns=(used_ns, used_ns))
    return root


def test_building_a_generation_evicts_least_recently_used_idle_ones(stored, tmp_path, monkeypatch) -> None:
    manager, citation, manifest = stored
    directory = tmp_path / "cache"
    now = time.time_ns()
    old = [_fake_generation(directory, letter * 64, now - (3 - index) * 10**9) for index, letter in enumerate("abc")]
    monkeypatch.setattr(cache, "KEEP_GENERATIONS", 2)
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        current = held.root
    # The new generation plus the most recently used old one remain.
    assert current.is_dir()
    assert [root.exists() for root in old] == [False, False, True]
    assert not (directory / ("a" * 64 + ".primed.json")).exists()
    # Lock files stay, so a waiter holding one keeps mutual exclusion.
    assert all((directory / (root.name + ".lock")).exists() for root in old)


def test_eviction_skips_a_held_generation(stored, tmp_path, monkeypatch) -> None:
    manager, citation, manifest = stored
    directory = tmp_path / "cache"
    now = time.time_ns()
    held_root = _fake_generation(directory, "a" * 64, now - 5 * 10**9)
    idle_root = _fake_generation(directory, "b" * 64, now - 4 * 10**9)
    monkeypatch.setattr(cache, "KEEP_GENERATIONS", 1)
    with (directory / (held_root.name + ".lock")).open("rb") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_SH)
        with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
            real = held.root.name
        assert held_root.is_dir()
        assert not idle_root.exists()
    # Once released, both idle generations are evictable.
    assert sorted(cache.evict_idle_generations(directory, keep=1, current="f" * 64)) == sorted(["a" * 64, real])


def test_warm_acquisition_stamps_last_use_without_eviction(stored, tmp_path) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        lock = held.root.parent / (held.root.name + ".lock")
    os.utime(lock, ns=(1, 1))
    other = _fake_generation(tmp_path / "cache", "a" * 64, 0)
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
        pass
    assert lock.stat().st_mtime_ns > 1
    assert other.is_dir(), "warm acquisitions never evict"


def test_interrupted_eviction_leaves_a_repairable_generation(stored) -> None:
    manager, citation, manifest = stored
    primed: list[Path] = []
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        root = held.root
    # Eviction removes the marker first; simulate a crash part way through the tree.
    (root.parent / (root.name + ".primed.json")).unlink()
    (root / "runtime").chmod(0o700)
    (root / "runtime/python").unlink()
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"
    assert len(primed) == 2


def test_eviction_requires_a_positive_limit(tmp_path) -> None:
    with pytest.raises(ValueError, match="at least"):
        cache.evict_idle_generations(tmp_path, keep=0, current="f" * 64)


def test_wait_budget_comes_from_the_environment_and_the_timeout_names_its_cause(stored, monkeypatch) -> None:
    manager, citation, manifest = stored
    monkeypatch.setenv(cache.WAIT_SECONDS_ENV, "0.5")
    assert cache.shared_runtime_wait_seconds() == 0.5
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        # Damaged content needs exclusive repair, which the live holder blocks: the timeout must
        # say so and name the setting rather than fail silently.
        target = held.root / "runtime/python"
        target.chmod(0o644)
        target.write_bytes(b"corrupt")
        started = time.monotonic()
        with (
            pytest.raises(TimeoutError, match=r"exclusive lock.*primed and held.*VCS_CORE_SHARED_RUNTIME_WAIT_SECONDS"),
            lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None),
        ):
            pytest.fail("repair bypassed a live holder")
        assert 0.4 < time.monotonic() - started < 5
    for invalid in ("0", "-1", "301", "soon"):
        monkeypatch.setenv(cache.WAIT_SECONDS_ENV, invalid)
        with pytest.raises(ValueError, match=cache.WAIT_SECONDS_ENV):
            cache.shared_runtime_wait_seconds()
    monkeypatch.delenv(cache.WAIT_SECONDS_ENV)
    assert cache.shared_runtime_wait_seconds() == cache.DEFAULT_WAIT_SECONDS


def test_timeout_behind_a_builder_names_the_build(stored, monkeypatch) -> None:
    manager, citation, manifest = stored
    directory = cache._cache_directory()
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        key = held.root.name
    staging = directory / (key + ".build.deadbeef")
    staging.mkdir()
    lock = os.open(directory / (key + ".lock"), os.O_RDWR)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with (
            pytest.raises(TimeoutError, match=r"shared lock.*being built by another process"),
            lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None, wait_seconds=0.3),
        ):
            pytest.fail("acquired a generation another process holds exclusively")
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        os.close(lock)
        staging.rmdir()


def test_timeout_description_survives_a_vanishing_staging_directory(tmp_path) -> None:
    """A staging directory removed between listing and stat must not replace the timeout it explains."""
    key = "a" * 64
    (tmp_path / (key + ".build.gone")).symlink_to(tmp_path / "removed-by-its-builder")
    assert cache._wait_description(tmp_path, key).endswith("another process may be about to build it")
    (tmp_path / (key + ".build.live")).mkdir()
    assert "is being built by another process" in cache._wait_description(tmp_path, key)


_CONTENDED = """
import json, sys, time
from pathlib import Path
from vcs_core.runtime_api import VcsCore, StoredFileImage
from vcs_core.file_images import FileImageManifest
import vcs_core._shared_runtime_cache as cache
workspace, citation, manifest, directory, barrier, index = sys.argv[1:]
cache._cache_directory = lambda: Path(directory)
core = VcsCore(workspace, substrates=[])
image = StoredFileImage.from_json(json.loads(citation))
expected = FileImageManifest(manifest.encode())
def prime(root):
    time.sleep(0.5)
    with (Path(directory) / 'priming-count').open('a') as stream:
        stream.write('1\\n')
(Path(barrier) / ('ready-' + index)).touch()
while not (Path(barrier) / 'go').exists():
    time.sleep(0.002)
with cache.lease_shared_runtime(core._world_storage(), image, expected, prime=prime, wait_seconds=4.0):
    time.sleep(1.5)
"""


@pytest.mark.parametrize("start", ["absent", "intact-without-marker"])
def test_waiters_share_a_generation_another_process_finished_instead_of_queueing(
    stored, tmp_path: Path, start: str
) -> None:
    """Waiters that asked for exclusive repair share the finished generation instead of outwaiting live holders.

    Before September 25 each waiter polled only for the exclusive lock. Once the builder held its
    lease, the others were admitted one live lease at a time, and the later ones timed out although
    the generation they waited to build had long been usable. The parent holds the shared lock for a
    second after release, so every child has found the generation unusable and asked for exclusive
    repair before any can repair it.

    ``absent`` is the shape of simultaneous first acquisitions of a large image. ``intact-without-marker``
    is what an interrupted priming, a cancelled build or an interrupted eviction leaves: the tree is
    correct, only its primed marker is missing, and priming it does not change its stat digest. A
    waiter must not treat that digest as refused, or it never takes the repaired generation's hint.
    """
    manager, citation, manifest = stored
    directory, barrier = tmp_path / "cache", tmp_path / "barrier"
    barrier.mkdir()
    if start == "intact-without-marker":
        with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
            built = held.root
        (directory / (built.name + ".primed.json")).unlink()
        assert built.is_dir()
    repo = Path(manager.store(citation.store_id).repo_path)
    workspace = str(next(parent.parent for parent in repo.parents if parent.name == ".vcscore"))
    common = [sys.executable, "-c", _CONTENDED, workspace, json.dumps(citation.to_json())]
    common += [manifest.canonical_bytes.decode(), str(directory), str(barrier)]
    children = [
        subprocess.Popen([*common, str(index)], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for index in range(5)
    ]
    try:
        deadline = time.monotonic() + 60
        while len(list(barrier.glob("ready-*"))) < len(children):
            early = [child for child in children if child.poll() is not None]
            if early:
                pytest.fail("a child exited before the barrier: " + early[0].communicate()[1].decode())
            if time.monotonic() > deadline:
                pytest.fail("children never reached the barrier")
            time.sleep(0.01)
        key = hashlib.sha256((cache._POLICY + "\0" + manifest.ref.digest).encode()).hexdigest()
        early_holder = cache._lock_file(directory / (key + ".lock"))
        try:
            fcntl.flock(early_holder, fcntl.LOCK_SH)
            (barrier / "go").touch()
            time.sleep(1.0)
        finally:
            fcntl.flock(early_holder, fcntl.LOCK_UN)
            os.close(early_holder)
        for child in children:
            _stdout, stderr = child.communicate(timeout=60)
            assert child.returncode == 0, stderr.decode(errors="replace")
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    assert (directory / "priming-count").read_text().splitlines() == ["1"]


def test_cancellation_during_a_build_leaves_a_retryable_generation(stored, monkeypatch) -> None:
    manager, citation, manifest = stored
    materialize, built = cache._materialize, []

    def materialize_then_cancel(*args, **kwargs):
        materialize(*args, **kwargs)
        built.append(True)

    monkeypatch.setattr(cache, "_materialize", materialize_then_cancel)
    primed: list[Path] = []
    with (
        pytest.raises(InterruptedError, match="cancelled"),
        lease_shared_runtime(manager, citation, manifest, prime=primed.append, cancelled=lambda: bool(built)),
    ):
        pytest.fail("a cancelled build was leased")
    directory = cache._cache_directory()
    assert built == [True]
    assert primed == []
    assert not list(directory.glob("*.build.*"))
    assert not list(directory.glob("*.primed.json"))
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"
    assert primed == [held.root], "the interrupted build was primed once by the next acquisition"


def test_the_wait_budget_counts_waiting_not_the_acquisitions_own_work() -> None:
    budget = cache._WaitBudget(1.0)
    before = budget.deadline
    with budget.working():
        time.sleep(0.05)
    assert budget.deadline - before >= 0.05


def test_a_refused_stat_digest_is_never_a_current_hint(stored) -> None:
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        root, recorded = held.root, held.stat_digest
    marker = root.parent / (root.name + ".primed.json")
    assert cache._looks_current(root, marker, manifest, set())
    assert not cache._looks_current(root, marker, manifest, {recorded})


def test_each_observed_state_is_named_and_answered(stored) -> None:
    """The four states an acquisition can find, from one generation, and what each one leads to."""
    manager, citation, manifest = stored
    primed: list[Path] = []
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        root, key, stats = held.root, held.root.name, held.stat_digest
    marker = root.parent / (root.name + ".primed.json")
    assert cache._observe(key, root, marker, manifest) == cache._Observation(cache._Seen.CURRENT, stats=stats)

    target = root / "runtime/python"
    target.chmod(target.stat().st_mode)  # a change time alone
    assert cache._observe(key, root, marker, manifest) == cache._Observation(cache._Seen.DRIFTED)
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"
    assert primed == [root, root], "drifted metadata over intact content is primed again, not rebuilt"

    recorded = cache._read_marker(marker, root, manifest)
    target.chmod(0o755)
    target.write_bytes(b"fixed-corrupter")  # a different size, so the stat digest also differs
    target.chmod(0o555)
    assert cache._observe(key, root, marker, manifest) == cache._Observation(cache._Seen.CORRUPT, vouched=recorded)
    forged = cache._stat_digest(root)
    cache._write_marker(marker, root, manifest, forged)  # a marker vouching for wrong content
    assert cache._observe(key, root, marker, manifest) == cache._Observation(cache._Seen.CORRUPT, vouched=forged)
    assert not cache._looks_current(root, marker, manifest, {forged})

    marker.unlink()
    assert cache._observe(key, root, marker, manifest) == cache._Observation(cache._Seen.UNPRIMED)
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"
    assert len(primed) == 3, "the corrupt tree was rebuilt and primed once"


def test_drift_under_a_live_holder_is_primed_again_without_waiting(stored) -> None:
    """Decision D9's precondition: metadata drift over intact content never queues behind live holders."""
    manager, citation, manifest = stored
    primed: list[Path] = []
    with lease_shared_runtime(manager, citation, manifest, prime=primed.append) as holder:
        target = holder.root / "runtime/python"
        target.chmod(target.stat().st_mode)  # a change time alone, while the holder is live
        assert cache._stat_digest(holder.root) != holder.stat_digest
        with lease_shared_runtime(manager, citation, manifest, prime=primed.append, wait_seconds=1) as again:
            assert again.root == holder.root
            cache.check_runtime_unchanged(again)
            other = holder.root.parent / (holder.root.name + ".lock")
            with other.open("rb") as stream, pytest.raises(BlockingIOError):
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The re-recorded marker means the next acquisition neither hashes twice nor primes again.
        with lease_shared_runtime(manager, citation, manifest, prime=primed.append, wait_seconds=1):
            pass
    assert primed == [holder.root, holder.root], "primed once more, under the shared lock"


def test_a_corrupt_generation_under_a_live_holder_waits_for_repair_instead_of_cycling(stored) -> None:
    """A marker that vouched for wrong content is never a hint: the waiter names the live holder."""
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as holder:
        root = holder.root
        target = root / "runtime/python"
        target.chmod(0o755)
        target.write_bytes(b"fixed-corrupter")
        target.chmod(0o555)
        marker = root.parent / (root.name + ".primed.json")
        cache._write_marker(marker, root, manifest, cache._stat_digest(root))  # vouches for wrong content
        with (
            pytest.raises(TimeoutError, match="held by live launches"),
            lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None, wait_seconds=1),
        ):
            pytest.fail("corrupt content was leased")
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
        assert (held.root / "runtime/python").read_bytes() == b"fixed-interpreter"


def _in_forked_child(action: Callable[[], str]) -> str:
    """Run ``action`` in a child made by ``fork()`` and return its result; the child never returns to pytest."""
    read_fd, write_fd = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # forking a multi-threaded test process
        child = os.fork()
    if child == 0:
        try:
            signal.alarm(30)  # a child blocked on an inherited lock fails the test instead of hanging it
            os.close(read_fd)
            try:
                result = action()
            except BaseException as exc:  # reported to the parent, which asserts on it
                result = "raised:" + type(exc).__name__
            os.write(write_fd, result.encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    with os.fdopen(read_fd, "rb") as stream:
        result = stream.read().decode()
    _pid, status = os.waitpid(child, 0)
    assert status == 0, f"forked child exited with status {status}"
    return result


def _attempt(manager, citation, manifest) -> str:
    try:
        with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None) as held:
            return "admitted:" + (held.root / "runtime/python").read_text()
    except (pygit2.GitError, KeyError, ValueError) as exc:
        return "refused:" + type(exc).__name__


def test_a_forked_child_does_not_inherit_backing_verdicts(stored) -> None:
    """D1/D6: a child made by fork is a fresh process; an inherited store object carries no verdicts."""
    manager, citation, manifest = stored
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
        pass
    _corrupt_backing_blob(manager, citation, manifest)
    # The accepted same-process consequence is unchanged: this store instance does not re-walk.
    assert _attempt(manager, citation, manifest) == "admitted:fixed-interpreter"
    assert _in_forked_child(lambda: _attempt(manager, citation, manifest)).startswith("refused:")


def test_a_forked_childs_first_cached_tree_acquisition_hashes_in_full(stored, monkeypatch) -> None:
    manager, citation, manifest = stored
    hashed: list[Path] = []
    inventory = cache.image_inventory

    def counted(root: Path):
        hashed.append(root)
        return inventory(root)

    monkeypatch.setattr(cache, "image_inventory", counted)
    for _ in range(2):
        with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
            pass
    assert len(hashed) == 1, "the parent hashes once, then reuses its own record"

    def child() -> str:
        before = len(hashed)
        with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
            pass
        return str(len(hashed) - before)

    assert _in_forked_child(child) == "1"
    with lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None):
        pass
    assert len(hashed) == 1, "the child's hash is not the parent's"


def test_a_forked_child_leaving_a_lease_keeps_the_parents_hold(stored) -> None:
    """flock locks belong to the shared open file description; only the acquiring process unlocks it."""
    manager, citation, manifest = stored
    context = lease_shared_runtime(manager, citation, manifest, prime=lambda _root: None)
    held = context.__enter__()
    try:

        def leave() -> str:
            context.__exit__(None, None, None)
            return "left"

        assert _in_forked_child(leave) == "left"
        probe = os.open(held.lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
    finally:
        context.__exit__(None, None, None)
    probe = os.open(held.lock_path, os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe)


def test_a_forked_child_is_not_blocked_by_a_lock_a_parent_thread_held(stored) -> None:
    """The hashed-generation record's lock is fresh in a child, even while a parent thread holds it."""
    manager, citation, manifest = stored
    held, release = threading.Event(), threading.Event()

    def hold_record() -> None:
        with cache._VERIFIED_LOCK:
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold_record)
    holder.start()
    assert held.wait(10)
    try:
        result = _in_forked_child(lambda: _attempt(manager, citation, manifest))
    finally:
        release.set()
        holder.join()
    assert result == "admitted:fixed-interpreter"
