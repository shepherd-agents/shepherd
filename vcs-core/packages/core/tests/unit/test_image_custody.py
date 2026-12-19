# under-test: vcs_core._image_custody
"""Real stored revisions and host-owned image lifetime, with no selected publication."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import select
import stat
import subprocess
import sys
from dataclasses import replace

import pytest
import vcs_core._image_custody as custody
from vcs_core.file_images import capture_file_image, combine_file_images
from vcs_core.runtime_api import PreparationImageRequest, PreparationPolicy, PreparationRequest, VcsCore
from vcs_core.spi import RawFilePut
from vcs_core.testing import HOST_CACHE_HOME_ENV, store_file_image_fixture


def NO_PRIME(_root):
    """Synthetic runtimes have no native code to load."""


@pytest.fixture
def stored(tmp_path):
    roots = (tmp_path / "runtime-source", tmp_path / "task-source")
    for root, directory in zip(roots, ("runtime", "task"), strict=True):
        (root / directory / "empty").mkdir(parents=True)
        (root / directory / "file").write_bytes(b"captured-\x00\xff")
    images = tuple(capture_file_image(root) for root in roots)
    workspace = tmp_path / "workspace"
    refs = store_file_image_fixture(workspace, images)
    policy = PreparationPolicy(
        tmp_path / "controls", (combine_file_images(*(im.manifest for im in images)).ref.digest,)
    )
    core = VcsCore(str(workspace), substrates=[], preparation_policy=policy)
    return core, policy, PreparationImageRequest("image-one", *refs), images


def directory(policy, request):
    return policy.staging_root / "images" / hashlib.sha256(request.attempt_id.encode()).hexdigest()


def test_runtime_lock_releases_when_worker_custody_is_released(stored, tmp_path, monkeypatch):
    core, policy, split, _images = stored
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(cache))
    lease = core.lease_preparation_image(split, core.preparation_capability(policy, split), prime=lambda _root: None)
    launch = PreparationRequest(
        split.attempt_id,
        lease,
        "runtime/file",
        "runtime/file",
        ("runtime", "task"),
        ".",
        {},
        b"",
    )
    runtime = lease._runtime_root
    assert runtime is not None
    lock_path = runtime.parent / (runtime.name + ".lock")
    assert lease._acquire(launch.attempt_id, launch.digest, launch.residue_ref) == directory(policy, split) / "image"
    with lock_path.open("rb") as stream, pytest.raises(BlockingIOError):
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    lease._release()
    with lock_path.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert lease.close().state == "clean"


def test_public_cleanup_releases_unacquired_live_runtime_lease(stored, tmp_path, monkeypatch):
    core, policy, split, _images = stored
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(cache))
    capability = core.preparation_capability(policy, split)
    lease = core.lease_preparation_image(split, capability, prime=lambda _root: None)
    runtime = lease._runtime_root
    assert runtime is not None
    lock_path = runtime.parent / (runtime.name + ".lock")
    assert core.cleanup_preparation_image(lease.residue_ref, capability).state == "clean"
    assert lease.close().state == "clean"
    with lock_path.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert lease._runtime_root is None


def test_directory_only_images_materialize_without_blob_parent(tmp_path):
    captures = []
    for name in ("runtime", "task"):
        root = tmp_path / name
        (root / name / "empty").mkdir(parents=True)
        captures.append(capture_file_image(root))
    refs = store_file_image_fixture(tmp_path / "workspace", tuple(captures))
    policy = PreparationPolicy(
        tmp_path / "control", (combine_file_images(*(im.manifest for im in captures)).ref.digest,)
    )
    core = VcsCore(str(tmp_path / "workspace"), substrates=[], preparation_policy=policy)
    request = PreparationImageRequest("empty", *refs)
    lease = core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    root = directory(policy, request) / "image"
    # The runtime lives in the shared cache; the private root holds only the task.
    assert (lease._runtime_root / "runtime/empty").is_dir()
    assert not (root / "runtime").exists()
    assert (root / "task/empty").is_dir()
    assert lease.close().state == "clean"


def test_contexts_with_identical_inputs_own_independent_refs_and_pins(stored):
    core, policy, request, _ = stored
    other_policy = replace(policy, staging_root=policy.staging_root.parent / "other-controls")
    other = VcsCore(str(policy.staging_root.parent / "workspace"), substrates=[], preparation_policy=other_policy)
    first = core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    second = other.lease_preparation_image(request, other.preparation_capability(other_policy, request), prime=NO_PRIME)
    cap = core.preparation_capability(policy, request)
    other_cap = other.preparation_capability(other_policy, request)
    launch = PreparationRequest(request.attempt_id, first, "runtime/file", "task/file", ("task",), ".", {}, b"")
    second_launch = replace(launch, image=second)
    assert launch.digest == second_launch.digest
    assert launch.residue_ref != second_launch.residue_ref
    assert first.residue_ref != second.residue_ref
    with pytest.raises(ValueError, match=r"another.*context"):
        other_cap.prepare(launch)
    with pytest.raises(ValueError, match=r"another.*context"):
        other_cap.cleanup(launch.residue_ref)
    with pytest.raises(ValueError, match=r"another.*context"):
        other.cleanup_preparation_image(first.residue_ref, other_cap)
    assert first.close().state == "clean"
    assert (directory(other_policy, request) / "image/task/file").exists()
    refs = subprocess.check_output(
        [
            "git",
            "--git-dir",
            str(core._world_storage().store(request.runtime_image.store_id).repo_path),
            "for-each-ref",
            "--format=%(refname)",
            "refs/vcscore/preparation-images/",
        ],
        text=True,
    ).splitlines()
    # Both components share a durable revision, but transient ownership is independent.
    assert len(refs) == 2
    assert all(second.residue_ref.split(":")[2] in ref for ref in refs)
    assert second.close().state == "clean"
    reopened = core.preparation_capability(policy, request)
    assert reopened.residue_ref(request.attempt_id, launch.digest) == cap.residue_ref(request.attempt_id, launch.digest)


@pytest.mark.parametrize("state", ["legacy", "missing", "relocated"])
def test_unscoped_or_replaced_context_does_not_adopt_custody(stored, tmp_path, state):
    core, policy, request, _ = stored
    image = core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    original = (policy.staging_root / "context.json").read_bytes()
    if state == "legacy":
        legacy = tmp_path / "legacy"
        legacy.mkdir(mode=0o700)
        (legacy / "claims").mkdir()
        policy = replace(policy, staging_root=legacy)
    elif state == "missing":
        (policy.staging_root / "context.json").unlink()
    else:
        copied = tmp_path / "copied"
        copied.mkdir(mode=0o700)
        (copied / "context.json").write_bytes(original)
        policy = replace(policy, staging_root=copied)
    try:
        with pytest.raises(ValueError, match=r"unscoped|relocated"):
            VcsCore(str(tmp_path / "workspace"), substrates=[], preparation_policy=policy).preparation_capability(
                policy, request
            )
        assert (
            tmp_path / "controls/images" / hashlib.sha256(request.attempt_id.encode()).hexdigest() / "image"
        ).exists()
    finally:
        (tmp_path / "controls/context.json").write_bytes(original)
        assert image.close().state == "clean"


def test_stored_images_preserve_content_and_shared_revision_retention(stored):
    core, policy, request, _ = stored
    lease = core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    second_request = replace(request, attempt_id="image-two")
    second = core.lease_preparation_image(
        second_request, core.preparation_capability(policy, second_request), prime=NO_PRIME
    )
    root = directory(policy, request) / "image"
    assert (root / "task/file").read_bytes() == b"captured-\x00\xff"
    assert (lease._runtime_root / "runtime/file").read_bytes() == b"captured-\x00\xff"
    assert not (root / "runtime").exists()
    assert lease.digest == policy.image_digests[0]
    assert lease.image_request == request
    assert lease.close().state == "clean"
    assert not root.exists()
    assert (directory(policy, second_request) / "image/task/file").read_bytes() == b"captured-\x00\xff"
    assert second.close().state == "clean"
    assert (
        core.cleanup_preparation_image(
            core.preparation_capability(policy, request).image_residue_ref(request.attempt_id),
            core.preparation_capability(policy, request),
        ).state
        == "clean"
    )
    with pytest.raises(ValueError, match="already claimed"):
        core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    assert core.world_oid() is None
    # Independently inspect retention: no selected head is needed to retain old images.
    refs = subprocess.check_output(
        [
            "git",
            "--git-dir",
            str(core._world_storage().store(request.runtime_image.store_id).repo_path),
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            "refs/vcscore/",
        ]
    ).decode()
    assert "refs/vcscore/artifact-images/" + request.runtime_image.head in refs
    assert "refs/vcscore/preparation-images/" not in refs


def test_fixed_image_permission_issues_exact_attempt_authority(stored):
    """Fixed-image permission also narrows to an issued request before custody operations."""
    core, policy, request, _ = stored
    cap = core.preparation_capability(policy, request)
    other = replace(request, attempt_id="other")
    other_cap = core.preparation_capability(policy, other)
    with pytest.raises(PermissionError, match="issued capability"):
        core.lease_preparation_image(request, policy, prime=NO_PRIME)
    with pytest.raises(PermissionError, match="bound request"):
        core.lease_preparation_image(other, cap, prime=NO_PRIME)
    image = core.lease_preparation_image(request, cap, prime=NO_PRIME)
    try:
        with pytest.raises(PermissionError, match="issued capability"):
            core.cleanup_preparation_image(image.residue_ref, policy)
        with pytest.raises(PermissionError, match="another attempt"):
            core.cleanup_preparation_image(image.residue_ref, other_cap)
        assert (directory(policy, request) / "image/task/file").exists()
    finally:
        assert image.close().state == "clean"


def test_reopened_host_cleans_only_owned_materialization(stored):
    core, policy, request, _ = stored
    core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    code = """import json,sys
from pathlib import Path
from vcs_core.runtime_api import VcsCore,PreparationPolicy,PreparationImageRequest,StoredFileImage
workspace,controls,digest,residue,images=sys.argv[1:]
p=PreparationPolicy(Path(controls),(digest,))
c=VcsCore(workspace,substrates=[],preparation_policy=p)
r=PreparationImageRequest("image-one",*(StoredFileImage.from_json(v) for v in json.loads(images)))
print(c.cleanup_preparation_image(residue,c.preparation_capability(p,r)).state)
"""
    workspace = policy.staging_root.parent / "workspace"
    result = subprocess.check_output(
        [
            sys.executable,
            "-c",
            code,
            str(workspace),
            str(policy.staging_root),
            policy.image_digests[0],
            core.preparation_capability(policy, request).image_residue_ref(request.attempt_id),
            json.dumps([request.runtime_image.to_json(), request.task_image.to_json()]),
        ],
        text=True,
    )
    assert result.strip() == "clean"
    assert not (directory(policy, request) / "image").exists()


def test_image_authorization_tamper_and_immutable_attempts(stored):
    core, policy, request, _ = stored
    with pytest.raises(PermissionError):
        core.preparation_capability(replace(policy, image_digests=("sha256:" + "0" * 64,)), request)
    lease = core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    with pytest.raises(ValueError, match="identity mismatch"):
        core.lease_preparation_image(
            replace(request, runtime_image=replace(request.runtime_image, resource_id="different")),
            core.preparation_capability(
                policy, replace(request, runtime_image=replace(request.runtime_image, resource_id="different"))
            ),
            prime=NO_PRIME,
        )
    path = directory(policy, request) / "image/task/file"
    path.chmod(0o644)
    path.write_bytes(b"modified")
    cap = core.preparation_capability(policy, request)
    result = cap.prepare(
        PreparationRequest(request.attempt_id, lease, "runtime/file", "task/file", ("task",), ".", {}, b"")
    )
    assert result.outcome == "refused"
    assert result.cleanup.state == "clean"
    assert lease.close().state == "clean"


def test_failure_during_materialization_and_cleanup_retry(stored, monkeypatch):
    core, policy, request, _ = stored
    original = custody.materialize_image

    def fail(*args):
        original(*args)
        raise OSError("injected materialization interruption")

    monkeypatch.setattr(custody, "materialize_image", fail)
    with pytest.raises(OSError):
        core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    root = directory(policy, request) / "image"
    assert root.exists()
    remove = custody.shutil.rmtree
    monkeypatch.setattr(custody.shutil, "rmtree", lambda _root: (_ for _ in ()).throw(OSError("busy")))
    assert (
        core.cleanup_preparation_image(
            core.preparation_capability(policy, request).image_residue_ref(request.attempt_id),
            core.preparation_capability(policy, request),
        ).state
        == "retry_required"
    )
    assert root.exists()
    monkeypatch.setattr(custody.shutil, "rmtree", remove)
    assert (
        core.cleanup_preparation_image(
            core.preparation_capability(policy, request).image_residue_ref(request.attempt_id),
            core.preparation_capability(policy, request),
        ).state
        == "clean"
    )
    assert not root.exists()
    assert core.world_oid() is None


def test_missing_or_dishonest_raw_blob_refuses_before_launch(stored, tmp_path):
    core, policy, request, images = stored
    forged = replace(images[1], blobs=(RawFilePut(images[1].blobs[0].path, b"wrong"),))
    refs = store_file_image_fixture(tmp_path / "workspace", (images[0], forged))
    dishonest = replace(request, runtime_image=refs[0], task_image=refs[1])
    with pytest.raises(ValueError, match=r"corrupt|bound"):
        core.lease_preparation_image(dishonest, core.preparation_capability(policy, dishonest), prime=NO_PRIME)
    assert (
        core.cleanup_preparation_image(
            core.preparation_capability(policy, dishonest).image_residue_ref(request.attempt_id),
            core.preparation_capability(policy, dishonest),
        ).state
        == "clean"
    )
    assert core.world_oid() is None


@pytest.mark.parametrize("change", [{"state": "unknown"}, {"close_requested": 0}, {"hold": {}}, {"digest": "bad"}])
def test_corrupt_custody_record_never_authorizes_cleanup(stored, change):
    core, policy, request, _ = stored
    core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    path = directory(policy, request) / "owner.json"
    original = path.read_bytes()
    value = json.loads(original)
    path.write_text(json.dumps({**value, **change}))
    with pytest.raises(ValueError):
        core.cleanup_preparation_image(
            core.preparation_capability(policy, request).image_residue_ref(request.attempt_id),
            core.preparation_capability(policy, request),
        )
    assert (path.parent / "image").is_dir()
    path.write_bytes(original)
    assert (
        core.cleanup_preparation_image(
            core.preparation_capability(policy, request).image_residue_ref(request.attempt_id),
            core.preparation_capability(policy, request),
        ).state
        == "clean"
    )


def test_materialization_modes_are_independent_of_host_umask(stored):
    core, policy, request, _ = stored
    previous = os.umask(0o077)
    try:
        lease = core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=NO_PRIME)
    finally:
        os.umask(previous)
    root = directory(policy, request) / "image"
    try:
        assert stat.S_IMODE((root / "task/empty").stat().st_mode) == 0o755
        assert stat.S_IMODE((root / "task/file").stat().st_mode) == 0o444
        # The shared runtime keeps each manifest mode without write bits.
        assert stat.S_IMODE((lease._runtime_root / "runtime/empty").stat().st_mode) == 0o555
    finally:
        assert lease.close().state == "clean"


def test_explicit_close_before_acquisition_survives_restart_and_lost_reply(stored):
    core, policy, request, _ = stored
    cap = core.preparation_capability(policy, request)
    path = directory(policy, request) / "owner.json"
    assert cap.read_image_cleanup().state == "retry_required"
    assert not path.exists()
    assert core.cleanup_preparation_image(cap.image_residue_ref(request.attempt_id), cap).state == "clean"
    original = path.read_bytes()
    foreign = replace(request, runtime_image=request.task_image, task_image=request.runtime_image)
    with pytest.raises(PermissionError, match="another image request"):
        core.cleanup_preparation_image(
            cap.image_residue_ref(request.attempt_id), core.preparation_capability(policy, foreign)
        )
    assert path.read_bytes() == original
    script = """import json,sys
from pathlib import Path
from vcs_core.runtime_api import VcsCore,PreparationPolicy,PreparationImageRequest,StoredFileImage
workspace,controls,digest,attempt,images=sys.argv[1:]
p=PreparationPolicy(Path(controls),(digest,))
c=VcsCore(workspace,substrates=[],preparation_policy=p)
r=PreparationImageRequest(attempt,*(StoredFileImage.from_json(v) for v in json.loads(images)))
cap=c.preparation_capability(p,r)
assert cap.read_image_cleanup().state=='clean'
assert c.cleanup_preparation_image(cap.image_residue_ref(attempt),cap).state=='clean'
try: c.lease_preparation_image(r,cap,prime=lambda _root:None)
except ValueError as error: assert 'already claimed' in str(error)
else: raise AssertionError('closed attempt was acquired')
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(policy.staging_root.parent / "workspace"),
            str(policy.staging_root),
            policy.image_digests[0],
            request.attempt_id,
            json.dumps([request.runtime_image.to_json(), request.task_image.to_json()]),
        ],
        check=True,
        timeout=15,
    )
    assert path.read_bytes() == original
    assert not path.with_name("image").exists()
    assert core.world_oid() is None


@pytest.mark.parametrize("boundary", ["before_lock", "materialization"])
def test_close_and_acquisition_are_serialized_across_processes(stored, boundary):
    core, policy, request, _ = stored
    cap = core.preparation_capability(policy, request)
    script = """import json,sys
from contextlib import contextmanager
from pathlib import Path
import vcs_core._image_custody as custody
from vcs_core.runtime_api import VcsCore,PreparationPolicy,PreparationImageRequest,StoredFileImage

workspace,controls,digest,attempt,images,boundary=sys.argv[1:]
p=PreparationPolicy(Path(controls),(digest,)); c=VcsCore(workspace,substrates=[],preparation_policy=p)
r=PreparationImageRequest(attempt,*(StoredFileImage.from_json(v) for v in json.loads(images)))
cap=c.preparation_capability(p,r)
def pause():
 print('READY',flush=True)
 assert sys.stdin.readline().strip()=='CONTINUE'
if boundary=='before_lock':
 actual=custody.control_lock
 @contextmanager
 def lock(*args,**kwargs):
  pause()
  with actual(*args,**kwargs) as locked: yield locked
 custody.control_lock=lock
else:
 actual=custody.materialize_image
 def materialize(*args):
  custody.materialize_image=actual
  pause()
  return actual(*args)
 custody.materialize_image=materialize
try: c.lease_preparation_image(r,cap,prime=lambda _root:None)
except ValueError as error: print(str(error),flush=True)
else: print('ACQUIRED',flush=True)
"""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            str(policy.staging_root.parent / "workspace"),
            str(policy.staging_root),
            policy.image_digests[0],
            request.attempt_id,
            json.dumps([request.runtime_image.to_json(), request.task_image.to_json()]),
            boundary,
        ],  # the session cache home is inherited through the environment
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert select.select([child.stdout], [], [], 15)[0], "child did not reach acquisition boundary"
        assert child.stdout.readline().strip() == "READY"
        cleanup = core.cleanup_preparation_image(cap.image_residue_ref(request.attempt_id), cap)
        assert cleanup.state == ("clean" if boundary == "before_lock" else "retry_required")
        output, errors = child.communicate("CONTINUE\n", timeout=15)
        assert child.returncode == 0, errors
        assert ("already claimed" in output) if boundary == "before_lock" else output.strip() == "ACQUIRED"
        assert core.cleanup_preparation_image(cap.image_residue_ref(request.attempt_id), cap).state == "clean"
        assert not (directory(policy, request) / "image").exists()
        assert core.world_oid() is None
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)


@pytest.mark.parametrize("residue", ["root", "pin"])
def test_absent_owner_with_unexplained_resources_cannot_be_declared_closed(stored, residue):
    core, policy, request, _ = stored
    cap = core.preparation_capability(policy, request)
    owner = cap._image_custody(core)
    if residue == "root":
        owner.root.mkdir(parents=True)
    else:
        custody.pin_image(owner.manager, request.runtime_image, owner._pin(0))
    with pytest.raises(ValueError, match="unexplained"):
        core.cleanup_preparation_image(cap.image_residue_ref(request.attempt_id), cap)
    assert not (owner.directory / "owner.json").exists()
    assert cap.read_image_cleanup().state == "retry_required"


def test_linux_profile_survives_custody_readback_and_cannot_be_relabelled(stored):
    _, policy, request, _ = stored
    profile = "linux-glibc-cpython312-nochild.v1"
    policy = replace(policy, profile=profile)
    request = replace(request, profile=profile)
    core = VcsCore(str(policy.staging_root.parent / "workspace"), substrates=[], preparation_policy=policy)
    cap = core.preparation_capability(policy, request)
    lease = core.lease_preparation_image(request, cap, prime=NO_PRIME)
    path = directory(policy, request) / "owner.json"
    original = path.read_bytes()
    assert lease.profile == profile
    try:
        for change in (
            {"profile": "macos-cpython312-nochild.v2"},
            {"schema": "vcs_core.preparation_image_owner.v2"},
        ):
            path.write_text(json.dumps({**json.loads(original), **change}))
            with pytest.raises(ValueError, match=r"correlation|schema"):
                core.cleanup_preparation_image(lease.residue_ref, cap)
        path.write_bytes(original)
        reopened = VcsCore(str(policy.staging_root.parent / "workspace"), substrates=[], preparation_policy=policy)
        assert (
            reopened.cleanup_preparation_image(
                lease.residue_ref, reopened.preparation_capability(policy, request)
            ).state
            == "clean"
        )
        with pytest.raises(PermissionError, match="configuration"):
            core.preparation_capability(policy, replace(request, profile="macos-cpython312-nochild.v2"))
    finally:
        path.write_bytes(original)
        assert lease.close().state == "clean"
