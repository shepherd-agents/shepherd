# under-test: vcs_core._preparation
"""Public bounded preparation records, issuance and native one-worker supervision."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace

import psutil
import pytest
import vcs_core._preparation as implementation
from vcs_core.runtime_api import (
    PREPARATION_CAPABILITY_VERSION,
    PreparationCancellation,
    PreparationCleanup,
    PreparationImageLease,
    PreparationLimits,
    PreparationPolicy,
    PreparationRequest,
    PreparationResult,
    VcsCore,
    version_surfaces,
)
from vcs_core.testing import (
    build_preparation_fixture,
    capture_preparation_fixture,
    local_preparation_available,
    local_preparation_profile,
    stored_preparation_fixture,
)


def NO_PRIME(_root):
    """Synthetic runtimes have no native code to load."""


BOOTSTRAP = """import ctypes,json,os,socket,sys,time
mode=os.environ.get("MODE", "positive")
if mode == "positive":
    import declaration
    print(json.dumps({"value":declaration.VALUE,"ambient":os.environ.get("PREP_SECRET")}))
elif mode == "echo":
    sys.stdout.buffer.write(sys.stdin.buffer.read())
elif mode in ("hang", "closed_stream_hang"):
    if mode == "closed_stream_hang":
        os.close(1); os.close(2)
    time.sleep(60)
elif mode in ("stdout", "stderr"):
    os.write(1 if mode == "stdout" else 2, b"x" * int(os.environ["COUNT"]))
    os._exit(0)
elif mode == "bad_encoding":
    os.write(1,b"\\xff")
elif mode == "exit":
    sys.exit(23)
elif mode == "attacks":
    results={}
    def deny(name, operation):
        try: operation()
        except OSError: results[name]="refused"
        else: raise AssertionError(name+" permitted")
    deny("host_read", lambda: open(os.environ["SECRET"]).read())
    deny("host_write", lambda: open(os.environ["WRITE"],"w"))
    deny("image_write", lambda: open("task/declaration.py","w"))
    deny("network", lambda: socket.socket().connect(("127.0.0.1", int(os.environ["PORT"]))))
    deny("inherited_fd", lambda: os.read(int(os.environ["FD"]),1))
    deny("fork", os.fork)
    deny("outside_exec", lambda: os.execv("/usr/bin/true", ["true"]))
    libc=ctypes.CDLL(None,use_errno=True)
    child=libc.fork()
    if child == 0: os._exit(99)
    assert child == -1, "native child permitted"
    results["native_fork"]="refused"
    print(json.dumps(results))
"""


def capability(tmp_path, image, *, attempt=None, **kwargs):
    policy = PreparationPolicy(tmp_path / "controls", (image.digest,), profile=image.profile, **kwargs)
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    core = VcsCore(str(workspace), substrates=[], preparation_policy=policy)
    image_request = image.image_request
    if attempt is not None:
        image_request = replace(image_request, attempt_id=attempt)
    return core.preparation_capability(policy, image_request)


def request(image, attempt="one", **kwargs):
    values = {
        "attempt_id": attempt,
        "profile": image.profile,
        "image": image,
        "interpreter": "runtime/bin/python3.12",
        "bootstrap": "task/bootstrap.py",
        "import_paths": ("task", "runtime/lib/python3.12", "runtime/lib/python3.12/lib-dynload"),
        "cwd": ".",
        "environment": {},
        "stdin": b"",
        "limits": PreparationLimits(wall_ms=10000),
    }
    values.update(kwargs)
    return PreparationRequest(**values)


@pytest.fixture
def tiny_image(tmp_path):
    root = tmp_path / "tiny"
    root.mkdir()
    (root / "task").mkdir()
    (root / "task/file").write_bytes(b"fixture")
    _, _, image = stored_preparation_fixture(tmp_path, capture_preparation_fixture(root))
    yield image
    image.close()


@pytest.fixture(scope="module")
def native_content(tmp_path_factory):
    if not local_preparation_available():
        if os.environ.get("PREPARATION_REQUIRE_NATIVE") == "1":
            pytest.fail("required native preparation host is unavailable")
        pytest.skip("requires macOS arm64 Conda CPython 3.12 native preparation host")
    root = tmp_path_factory.mktemp("prepared-native") / "image"
    build_preparation_fixture(root, {"bootstrap.py": BOOTSTRAP, "declaration.py": "VALUE = 42\n"})
    return capture_preparation_fixture(root)


@pytest.fixture
def native_image(tmp_path, native_content):
    _, policy, lease = stored_preparation_fixture(tmp_path, native_content, profile=local_preparation_profile())
    root = policy.staging_root / "images" / lease.residue_ref.split(":")[-1] / "image"
    yield lease, root
    lease.close()


@contextmanager
def another_image(tmp_path, image, attempt):
    policy = PreparationPolicy(tmp_path / "controls", (image.digest,), profile=image.profile)
    core = VcsCore(str(tmp_path / "workspace"), substrates=[], preparation_policy=policy)
    image_request = replace(image.image_request, attempt_id=attempt)
    lease = core.lease_preparation_image(
        image_request, core.preparation_capability(policy, image_request), prime=NO_PRIME
    )
    try:
        yield lease
    finally:
        assert lease.close().state == "clean"


def test_configuration_is_independent_explicit_authority(tmp_path, tiny_image):
    assert PREPARATION_CAPABILITY_VERSION == "v4"
    assert version_surfaces()["preparation_capability"] == PREPARATION_CAPABILITY_VERSION
    policy = PreparationPolicy(tmp_path / "controls", (tiny_image.digest,))
    core = VcsCore(str(tmp_path), substrates=[])
    with pytest.raises(PermissionError):
        core.preparation_capability(policy, tiny_image.image_request)
    core = VcsCore(str(tmp_path), substrates=[], preparation_policy=policy)
    with pytest.raises(PermissionError):
        core.preparation_capability(replace(policy, staging_root=tmp_path / "other"), tiny_image.image_request)
    with pytest.raises(PermissionError):
        PreparationImageLease(tmp_path, tiny_image.digest, issuer=object(), custody=None, request=None)


def test_unavailable_backend_refuses_before_image_acquisition(tmp_path, tiny_image, monkeypatch):
    cap = capability(tmp_path, tiny_image)
    tiny_image.close()
    monkeypatch.setattr(implementation, "_native_available", lambda profile: False)
    monkeypatch.setattr(
        implementation.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("launched without backend")
    )
    result = cap.prepare(request(tiny_image))
    assert result.outcome == "refused"
    assert result.returncode is None
    assert result.cleanup.state == "clean"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("interpreter", "x/../python"),
        ("bootstrap", "x/."),
        ("cwd", "x/"),
        ("environment", {"PYTHONPATH": "outside"}),
        ("environment", {"LD_PRELOAD": "outside"}),
        ("stdin", b"x" * 65537),
        ("scratch", "scratch"),
        ("profile", "linux"),
    ],
    ids=[
        "parent-path",
        "dot-path",
        "trailing-slash",
        "python-env",
        "loader-env",
        "input-overflow",
        "scratch",
        "profile",
    ],
)
def test_invalid_requests_refuse(tiny_image, field, value):
    with pytest.raises(ValueError):
        request(tiny_image, **{field: value})


def test_identity_environment_and_exact_records(tiny_image):
    environment = {"OFFSET": "3"}
    first = request(tiny_image, environment=environment)
    environment["OFFSET"] = "9"
    assert first.environment["OFFSET"] == "3"
    assert first.digest == replace(first, attempt_id="two").digest
    assert first.residue_ref != replace(first, attempt_id="two").residue_ref
    assert first.digest != replace(first, limits=PreparationLimits(wall_ms=1000)).digest
    with pytest.raises(ValueError):
        PreparationLimits(wall_ms=True)
    result = PreparationResult(
        "one", first.digest, "exited", 0, b"\xff", b"", 1, 0, 1, PreparationCleanup("clean"), first.residue_ref
    )
    assert PreparationResult.from_json(result.to_json()) == result
    with pytest.raises(ValueError):
        PreparationResult.from_json({**result.to_json(), "stdout_bytes": True})


def test_refusal_and_replay_cannot_launch_or_rebind(tmp_path, tiny_image):
    cap = capability(tmp_path, tiny_image)
    first = request(tiny_image)
    result = cap.prepare(first)
    assert result.outcome == "refused"
    assert result.cleanup.state == "clean"
    assert cap.prepare(first) == result
    assert cap.cleanup(first.residue_ref).state == "clean"
    with pytest.raises(ValueError, match="identity reused"):
        cap.prepare(replace(first, stdin=b"changed"))
    with pytest.raises(PermissionError, match="another attempt"):
        cap.residue_ref("unknown", "sha256:" + "0" * 64)
    assert cap.cleanup(cap.residue_ref("one", "sha256:" + "0" * 64)).state == "retry_required"


def test_receipt_reopens_after_image_cleanup_with_recorded_request_bounds(tmp_path, tiny_image):
    """Readback needs exact authority and retained bounds, without reacquiring a lease."""
    cap = capability(tmp_path, tiny_image)
    launch = request(tiny_image, limits=PreparationLimits(stdout_bytes=1))
    result = cap.prepare(launch)
    assert result.outcome == "refused"
    assert tiny_image.close().state == "clean"
    reopened = capability(tmp_path, tiny_image)
    assert reopened.read_result(launch.residue_ref) == result
    directory = tmp_path / "controls" / launch.residue_ref.split(":")[-1]
    forged = replace(result, stdout=b"abc", stdout_bytes=3)
    (directory / "result.json").write_text(json.dumps(forged.to_json()))
    with pytest.raises(ValueError, match="request bounds"):
        reopened.read_result(launch.residue_ref)


@pytest.mark.parametrize("change", [{"schema": "old"}, {"image_request_digest": "sha256:" + "0" * 64}])
def test_process_owner_mismatch_refuses_before_cancellation(tmp_path, tiny_image, change):
    """Process cleanup checks retained ownership before writing cancellation state."""
    cap = capability(tmp_path, tiny_image)
    launch = request(tiny_image)
    cap.prepare(launch)
    directory = tmp_path / "controls" / launch.residue_ref.split(":")[-1]
    owner = directory / "owner.json"
    owner.write_text(json.dumps({**json.loads(owner.read_bytes()), **change}))
    with pytest.raises((ValueError, PermissionError)):
        cap.cleanup(launch.residue_ref)
    assert not (directory / "cancel.json").exists()


def test_cleanup_deadline_does_not_wait_on_a_stalled_terminal_lock(tmp_path, tiny_image):
    limits = PreparationLimits(cleanup_ms=50)
    cap = capability(tmp_path, tiny_image, limits=limits)
    first = request(tiny_image, limits=limits)
    assert cap.prepare(first).cleanup.state == "clean"
    directory = tmp_path / "controls" / first.residue_ref.split(":")[-1]
    receipt = directory / "result.json"
    hidden = directory / "unavailable-result.json"
    # Simulate a sealer holding the journal lock before the terminal record appears.
    receipt.rename(hidden)
    try:
        with (directory / "control.lock").open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            start = time.monotonic()
            assert cap.cleanup(first.residue_ref).state == "retry_required"
            assert time.monotonic() - start < 1
            fcntl.flock(stream, fcntl.LOCK_UN)
    finally:
        hidden.rename(receipt)
    assert cap.cleanup(first.residue_ref).state == "clean"


def test_published_context_cleanup_does_not_wait_on_issuer_lock(tmp_path, tiny_image):
    cap = capability(tmp_path, tiny_image)
    first = request(tiny_image)
    assert cap.prepare(first).cleanup.state == "clean"
    with (tmp_path / "controls/control.lock").open("a+b") as stream, ThreadPoolExecutor(max_workers=1) as pool:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            assert pool.submit(cap.cleanup, first.residue_ref).result(timeout=1).state == "clean"
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def test_native_positive_replay_sealed_cancellation_and_bytes(tmp_path, native_image, monkeypatch):
    image, _ = native_image
    monkeypatch.setenv("PREP_SECRET", "SYNTHETIC-NOT-INHERITED")
    cap = capability(tmp_path, image)
    first = request(image, limits=PreparationLimits(wall_ms=10000))
    result = cap.prepare(first)
    assert (result.outcome, result.returncode, result.cleanup.state) == ("exited", 0, "clean"), result
    assert json.loads(result.stdout) == {"value": 42, "ambient": None}
    token = PreparationCancellation()
    token.cancel()
    assert cap.prepare(first, cancellation=token) == result
    with another_image(tmp_path, image, "cancel-before-launch") as cancelled_image:
        cancelled = capability(tmp_path, cancelled_image).prepare(
            request(cancelled_image, "cancel-before-launch"), cancellation=token
        )
        assert cancelled.outcome == "cancelled"
        assert cancelled.returncode is None
    with another_image(tmp_path, image, "invalid-utf8") as raw_image:
        raw = capability(tmp_path, raw_image).prepare(
            request(raw_image, "invalid-utf8", environment={"MODE": "bad_encoding"})
        )
        assert raw.stdout == b"\xff"
        assert raw.cleanup.state == "clean"
    with another_image(tmp_path, image, "maximum-input") as echo_image:
        echo = capability(tmp_path, echo_image).prepare(
            request(echo_image, "maximum-input", stdin=b"x" * 65536, environment={"MODE": "echo"})
        )
        assert echo.stdout == b"x" * 65536
        assert echo.outcome == "exited"


@pytest.mark.parametrize(
    ("stream", "limit", "excess"),
    [
        ("stdout", 65536, 0),
        ("stdout", 65536, 1),
        ("stdout", 65536, 4464),
        ("stderr", 8192, 0),
        ("stderr", 8192, 1),
        ("stderr", 8192, 3808),
    ],
)
def test_native_exact_stream_boundaries(tmp_path, native_image, stream, limit, excess):
    image, _ = native_image
    result = capability(tmp_path, image).prepare(
        request(image, environment={"MODE": stream, "COUNT": str(limit + excess)})
    )
    assert result.outcome == ("output_limit" if excess else "exited"), result
    assert result.cleanup.state == "clean"
    assert len(getattr(result, stream)) == limit
    assert getattr(result, stream + "_bytes") == limit + min(excess, 1)


@pytest.mark.parametrize("mode", ["hang", "closed_stream_hang"])
def test_native_deadline_includes_blocked_input_and_closed_streams(tmp_path, native_image, mode):
    image, _ = native_image
    result = capability(tmp_path, image).prepare(
        request(image, stdin=b"x" * 65536, environment={"MODE": mode}, limits=PreparationLimits(wall_ms=300))
    )
    assert result.outcome == "timed_out", result
    assert result.cleanup.state == "clean"
    assert result.elapsed_ms < 4000


def test_native_cancel_and_ordinary_exit(tmp_path, native_image):
    image, _ = native_image
    cap = capability(tmp_path, image)
    token = PreparationCancellation()
    timer = threading.Timer(0.5, token.cancel)
    timer.start()
    try:
        result = cap.prepare(request(image, environment={"MODE": "hang"}), cancellation=token)
    finally:
        timer.join()
    assert result.outcome == "cancelled", result
    assert result.cleanup.state == "clean", result
    with another_image(tmp_path, image, "ordinary-exit") as failed_image:
        failed = capability(tmp_path, failed_image).prepare(
            request(failed_image, "ordinary-exit", environment={"MODE": "exit"})
        )
        assert (failed.outcome, failed.returncode, failed.cleanup.state) == ("exited", 23, "clean")


@pytest.mark.loopback
def test_native_attacks_before_declaration_import(tmp_path, native_image):
    import socket

    image, _ = native_image
    secret = tmp_path / "synthetic-secret"
    secret.write_text("SYNTHETIC-READ-DENIED")
    target = tmp_path / "untouched"
    # Independent positive listener/read/FD controls prevent false refusal evidence.
    with socket.socket() as listener, secret.open("rb") as stream:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with socket.create_connection(listener.getsockname()):
            connection, _ = listener.accept()
            connection.close()
        assert stream.read() == b"SYNTHETIC-READ-DENIED"
        os.set_inheritable(stream.fileno(), True)
        result = capability(tmp_path, image).prepare(
            request(
                image,
                environment={
                    "MODE": "attacks",
                    "SECRET": str(secret),
                    "WRITE": str(target),
                    "FD": str(stream.fileno()),
                    "PORT": str(listener.getsockname()[1]),
                },
            )
        )
    assert (result.outcome, result.returncode, result.cleanup.state) == ("exited", 0, "clean"), result
    assert set(json.loads(result.stdout).values()) == {"refused"}
    assert len(json.loads(result.stdout)) == 8
    assert not target.exists()
    assert secret.read_text() == "SYNTHETIC-READ-DENIED"


def test_native_owner_loss_reopens_durable_cleanup(tmp_path, native_image):
    image, _ = native_image
    cap = capability(tmp_path, image, attempt="owner-loss")
    first = request(image, "owner-loss", environment={"MODE": "hang"}, limits=PreparationLimits(wall_ms=10000))
    # The owner's lease reuses this runtime generation in the session's shared cache.
    interpreter = str(image._runtime_root / "runtime/bin/python3.12")
    code = """import sys,json
from pathlib import Path
from vcs_core.runtime_api import VcsCore,PreparationPolicy,PreparationImageRequest,StoredFileImage,PreparationRequest,PreparationLimits
from vcs_core.testing import local_preparation_profile
profile=local_preparation_profile()
controls,workspace,digest,images,ready=sys.argv[1:]
policy=PreparationPolicy(Path(controls),(digest,),profile=profile)
core=VcsCore(workspace,substrates=[],preparation_policy=policy)
image_request=PreparationImageRequest("owner-loss",*(StoredFileImage.from_json(ref) for ref in json.loads(images)),profile=profile)
cap=core.preparation_capability(policy,image_request)
image=core.lease_preparation_image(image_request,cap,prime=lambda _root:None)
request=PreparationRequest("owner-loss",image,"runtime/bin/python3.12","task/bootstrap.py",("task","runtime/lib/python3.12","runtime/lib/python3.12/lib-dynload"),".",{"MODE":"hang"},b"",PreparationLimits(wall_ms=10000),profile=profile)
Path(ready).touch(exist_ok=False)
cap.prepare(request)
"""
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            code,
            str(tmp_path / "controls"),
            str(tmp_path / "workspace"),
            image.digest,
            json.dumps([image.image_request.runtime_image.to_json(), image.image_request.task_image.to_json()]),
            str(tmp_path / "owner-ready"),
        ]  # the session cache home is inherited through the environment
    )
    worker = None
    try:
        # Opening the host and verifying its stored runtime can take longer
        # than the worker's entire execution limit. Bound setup independently.
        ready = tmp_path / "owner-ready"
        setup_deadline = time.monotonic() + 60
        while not ready.exists() and process.poll() is None and time.monotonic() < setup_deadline:
            time.sleep(0.01)
        assert ready.exists(), f"preparation owner did not finish setup (exit={process.poll()})"
        deadline = time.monotonic() + 10
        parent = psutil.Process(process.pid)
        while worker is None and time.monotonic() < deadline:
            for child in parent.children(recursive=True):
                if any(interpreter == arg for arg in child.cmdline()):
                    worker = child
                    break
            time.sleep(0.01)
        assert worker is not None, "owner-loss case must observe a real worker first"
        process.kill()
        process.wait(timeout=5)

        receipt = tmp_path / "controls" / first.residue_ref.split(":")[-1] / "result.json"
        deadline = time.monotonic() + 5
        while not receipt.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert receipt.exists(), "independent supervisor did not seal an owner-loss receipt"
        result = PreparationResult.from_json(json.loads(receipt.read_bytes()))
        assert result.outcome == "cancelled", result
        assert result.cleanup.state == "clean", result
        assert not worker.is_running(), "worker survived its clean receipt"
        reopened = capability(tmp_path, image, attempt="owner-loss")
        assert reopened.cleanup(first.residue_ref).state == "clean"
        assert reopened.cleanup(first.residue_ref).state == "clean"
        assert reopened.read_result(first.residue_ref) == result
        policy = PreparationPolicy(tmp_path / "controls", (image.digest,), profile=image.profile)
        core = VcsCore(str(tmp_path / "workspace"), substrates=[], preparation_policy=policy)
        authority = core.preparation_capability(policy, replace(image.image_request, attempt_id="owner-loss"))
        assert core.cleanup_preparation_image(cap.image_residue_ref("owner-loss"), authority).state == "clean"
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


def test_native_cleanup_retry_retains_custody_until_supervisor_recovers(tmp_path, native_image):
    image, _ = native_image
    limits = PreparationLimits(wall_ms=10000, cleanup_ms=50)
    cap = capability(tmp_path, image, limits=limits)
    first = request(image, environment={"MODE": "hang"}, limits=limits)
    results = []
    thread = threading.Thread(target=lambda: results.append(cap.prepare(first)), daemon=True)
    thread.start()
    supervisor = None
    try:
        deadline = time.monotonic() + 10
        while supervisor is None and time.monotonic() < deadline:
            for child in psutil.Process().children():
                if any(arg.endswith("_preparation_supervisor.py") for arg in child.cmdline()) and child.children():
                    supervisor = child
                    break
            time.sleep(0.01)
        assert supervisor is not None, "cleanup retry requires a real active worker"
        supervisor.suspend()
        image.close()
        pending = cap.cleanup(first.residue_ref)
        assert pending == PreparationCleanup("retry_required", first.residue_ref)
        supervisor.resume()
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert results[0].outcome == "cancelled"
        assert results[0].cleanup.state == "clean"
        assert cap.cleanup(first.residue_ref).state == "clean"
        with pytest.raises(PermissionError, match="another attempt"):
            cap.prepare(replace(first, attempt_id="released-image"))
    finally:
        if supervisor is not None and supervisor.is_running():
            supervisor.resume()
        thread.join(timeout=15)


def test_worker_roots_must_be_disjoint_on_every_host(tmp_path) -> None:
    runtime = tmp_path / "cache" / "generation"
    task = tmp_path / "private" / "task"
    nested = runtime / "task"
    for path in (runtime, task, nested):
        path.mkdir(parents=True)
    implementation.require_disjoint_worker_roots(task, runtime)
    with pytest.raises(ValueError, match="disjoint"):
        implementation.require_disjoint_worker_roots(nested, runtime)
    with pytest.raises(ValueError, match="disjoint"):
        implementation.require_disjoint_worker_roots(runtime.parent, runtime)
    with pytest.raises(ValueError, match="disjoint"):
        implementation.require_disjoint_worker_roots(runtime, runtime)
    link = tmp_path / "link"
    link.symlink_to(task)
    with pytest.raises(ValueError, match="links"):
        implementation.require_disjoint_worker_roots(link, runtime)
