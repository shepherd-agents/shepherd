# under-test: vcs_core._preparation_supervisor
"""Real pipe/child cleanup with controlled signalling and disposal failures.

These portable tests substitute a plain child for the native launcher. Native
profile and output-boundary qualification lives in test_preparation.py.
"""

from __future__ import annotations

import errno
import fcntl
import os
import subprocess
import sys
import time

import pytest
import vcs_core._preparation_supervisor as supervisor


@pytest.mark.parametrize("fault", ["signal_exit", "signal_live", "wait", "stream"])
def test_signal_error_cannot_skip_bounded_reaping(tmp_path, monkeypatch, fault):
    popen = subprocess.Popen
    process = None
    wait = None
    wait_calls = []
    stream = None

    def launch(*_args, **kwargs):
        nonlocal process, wait, stream
        # Hold the writer alive after overflowing so the signal branch is reached.
        process = popen([sys.executable, "-c", "import os,time;os.write(1,b'x'*65537);time.sleep(60)"], **kwargs)
        wait = process.wait

        def observe_wait(*, timeout):
            wait_calls.append(timeout)
            if fault == "wait":
                raise OSError("injected wait failure")
            return wait(timeout=timeout)

        monkeypatch.setattr(process, "wait", observe_wait)
        if fault == "stream":
            stream = process.stderr

            class FailedClose:
                def fileno(self):
                    return stream.fileno()

                def close(self):
                    raise OSError("injected stream close failure")

            process.stderr = FailedClose()
        return process

    def signal_error(pid, _signal):
        assert pid == process.pid
        if fault != "signal_live":
            # Dispose of the same live child for the exit-race case; an EPERM
            # result by itself must never supply the termination evidence.
            process.kill()
            wait(timeout=5)
        raise PermissionError(errno.EPERM, "injected signal failure")

    set_blocking = supervisor.os.set_blocking
    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    monkeypatch.setattr(supervisor, "_owner_lost", lambda: False)
    monkeypatch.setattr(supervisor.os, "killpg", signal_error)
    monkeypatch.setattr(supervisor.os, "set_blocking", lambda fd, flag: None if fd == 0 else set_blocking(fd, flag))
    lock = os.open(tmp_path / "runtime.lock", os.O_CREAT | os.O_RDWR, 0o600)
    config = {
        "root": str(tmp_path),
        "runtime_root": str(tmp_path),
        "runtime_lock_fd": lock,
        "runtime_lock_path": str(tmp_path / "runtime.lock"),
        "interpreter": "unused",
        "bootstrap": "unused",
        "import_paths": [],
        "cwd": ".",
        "environment": {},
        "stdin": "",
        "start_ns": time.monotonic_ns(),
        "limits": {"wall_ms": 5000, "cleanup_ms": 50, "stdout_bytes": 65536, "stderr_bytes": 8192},
        "attempt_id": "cleanup-fault",
        "request_digest": "sha256:" + "1" * 64,
        "residue_ref": "synthetic",
        "profile": "synthetic",
    }
    try:
        result = supervisor.supervise(config, tmp_path)
        assert result["outcome"] == "output_limit"
        assert result["stdout_bytes"] == 65537
        assert len(wait_calls) == 1
        assert 0 <= wait_calls[0] <= 0.05
        assert result["cleanup"]["state"] == ("clean" if fault == "signal_exit" else "retry_required")
        if fault == "signal_live":
            assert process.poll() is None
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            wait(timeout=5)
        if stream is not None:
            stream.close()
        os.close(lock)


def test_supervisor_holds_its_own_runtime_lock_beyond_the_parent_release(tmp_path, monkeypatch):
    """The generation stays held for the worker's lifetime even when the parent unlocks early.

    ``flock`` locks belong to open file descriptions, so the inherited descriptor alone would
    be released by the parent's unlock. The supervisor takes its own shared lock first.
    """
    popen = subprocess.Popen
    lock_path = tmp_path / "runtime.lock"
    parent = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(parent, fcntl.LOCK_SH)
    process = None
    observed: dict[str, bool] = {}

    def exclusive_available() -> bool:
        with lock_path.open("rb") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            return True

    def launch(*_args, **kwargs):
        nonlocal process
        process = popen([sys.executable, "-c", "import sys;sys.stdin.read()"], **kwargs)
        # The parent releases and closes its descriptor while the worker is still running.
        fcntl.flock(parent, fcntl.LOCK_UN)
        os.close(parent)
        observed["evictable_while_worker_runs"] = exclusive_available()
        return process

    set_blocking = supervisor.os.set_blocking
    monkeypatch.setattr(supervisor.subprocess, "Popen", launch)
    monkeypatch.setattr(supervisor, "_owner_lost", lambda: False)
    monkeypatch.setattr(supervisor.os, "set_blocking", lambda fd, flag: None if fd == 0 else set_blocking(fd, flag))
    config = {
        "root": str(tmp_path),
        "runtime_root": str(tmp_path),
        "runtime_lock_fd": parent,
        "runtime_lock_path": str(lock_path),
        "interpreter": "unused",
        "bootstrap": "unused",
        "import_paths": [],
        "cwd": ".",
        "environment": {},
        "stdin": "",
        "start_ns": time.monotonic_ns(),
        "limits": {"wall_ms": 5000, "cleanup_ms": 500, "stdout_bytes": 65536, "stderr_bytes": 8192},
        "attempt_id": "lock-lifetime",
        "request_digest": "sha256:" + "1" * 64,
        "residue_ref": "synthetic",
        "profile": "synthetic",
    }
    try:
        result = supervisor.supervise(config, tmp_path)
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    assert result["outcome"] == "exited"
    assert observed == {"evictable_while_worker_runs": False}
    assert exclusive_available(), "the supervisor releases its lock only after the worker is reaped"


def test_supervisor_refuses_to_launch_without_the_runtime_lock(tmp_path, monkeypatch):
    lock_path = tmp_path / "runtime.lock"
    holder = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    launched = []
    set_blocking = supervisor.os.set_blocking
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *a, **k: launched.append(a))
    monkeypatch.setattr(supervisor, "_owner_lost", lambda: False)
    monkeypatch.setattr(supervisor.os, "set_blocking", lambda fd, flag: None if fd == 0 else set_blocking(fd, flag))
    config = {
        "root": str(tmp_path),
        "runtime_root": str(tmp_path),
        "runtime_lock_fd": holder,
        "runtime_lock_path": str(lock_path),
        "interpreter": "unused",
        "bootstrap": "unused",
        "import_paths": [],
        "cwd": ".",
        "environment": {},
        "stdin": "",
        "start_ns": time.monotonic_ns() - 4_900_000_000,
        "limits": {"wall_ms": 5000, "cleanup_ms": 50, "stdout_bytes": 65536, "stderr_bytes": 8192},
        "attempt_id": "lock-refused",
        "request_digest": "sha256:" + "1" * 64,
        "residue_ref": "synthetic",
        "profile": "synthetic",
    }
    try:
        result = supervisor.supervise(config, tmp_path)
    finally:
        os.close(holder)
    assert result["outcome"] == "launch_failed"
    assert launched == []
