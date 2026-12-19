# under-test: vcs_core._confined_process
"""The confined launch boundary owns cleanup without replacing the primary failure."""

import json
import subprocess
from types import SimpleNamespace

import pytest
from vcs_core import _confined_process


def _child(primary=None, *, kill_error=None, wait_error=None):
    pipe = SimpleNamespace(closed=False)
    pipe.close = lambda: setattr(pipe, "closed", True)
    child = SimpleNamespace(pid=42, returncode=None, stdout=pipe, stderr=pipe, killed=False, waits=[])

    def communicate():
        if primary is not None:
            raise primary
        child.returncode = 7
        return "captured stdout", "captured stderr"

    def kill():
        if kill_error is not None:
            raise kill_error
        child.killed = True

    def wait(*, timeout):
        child.waits.append(timeout)
        if wait_error is not None:
            raise wait_error
        child.returncode = -9
        return child.returncode

    child.communicate = communicate
    child.poll = lambda: child.returncode
    child.kill = kill
    child.wait = wait
    return child


def test_normal_result_and_capture_options_are_preserved(monkeypatch):
    child = _child()
    calls = []

    def popen(*args, **kwargs):
        calls.append((args, kwargs))
        return child

    monkeypatch.setattr(subprocess, "Popen", popen)
    result = _confined_process.run_confined_process(["captured-python", "task"], cwd="/carrier", env={"LANG": "C"})
    assert result.args == ["captured-python", "task"]
    assert result.returncode == 7
    assert result.stdout == "captured stdout"
    assert result.stderr == "captured stderr"
    assert calls == [
        (
            (["captured-python", "task"],),
            {"cwd": "/carrier", "env": {"LANG": "C"}, "stdout": -1, "stderr": -1, "text": True},
        )
    ]
    assert not child.killed


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_interrupt_kills_and_reaps_only_its_owned_child(monkeypatch, kind):
    primary = kind("original stop")
    child = _child(primary)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: child)
    with pytest.raises(kind) as raised:
        _confined_process.run_confined_process(["child"], cwd="/carrier", env={})
    assert raised.value is primary
    assert child.killed
    assert child.waits == [5.0]
    assert child.stdout.closed
    assert primary._vcscore_child_cleanup["reaped"] is True
    assert primary._vcscore_child_cleanup["returncode"] == -9
    assert primary._vcscore_child_cleanup["secondary_errors"] == []


def test_cleanup_failures_preserve_interrupt_and_live_retry_owner(monkeypatch):
    primary = KeyboardInterrupt("original stop")
    child = _child(primary, kill_error=OSError("kill refused"), wait_error=subprocess.TimeoutExpired("child", 5))
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: child)
    with pytest.raises(KeyboardInterrupt) as raised:
        _confined_process.run_confined_process(["child"], cwd="/carrier", env={})
    assert raised.value is primary
    assert primary._vcscore_interrupted_child is child
    diagnostic = primary._vcscore_child_cleanup
    assert diagnostic["reaped"] is False
    assert diagnostic["returncode"] is None
    assert [error["phase"] for error in diagnostic["secondary_errors"]] == ["child_kill", "child_reap"]
    assert diagnostic["retry_owner"] == "error._vcscore_interrupted_child"
    assert json.loads(primary.__notes__[-1].split(": ", 1)[1]) == diagnostic
    assert child.waits == [5.0]


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_reaped_child_pipe_cleanup_failure_keeps_exact_pipe_owner(monkeypatch, kind):
    primary = kind("original stop")
    child = _child(primary)
    pending = child.stdout

    def close_failed():
        raise OSError("stdout pipe close failed")

    pending.close = close_failed
    child.stderr = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: child)
    with pytest.raises(kind) as raised:
        _confined_process.run_confined_process(["child"], cwd="/carrier", env={})
    assert raised.value is primary
    diagnostic = primary._vcscore_child_cleanup
    assert diagnostic["reaped"] is True
    assert diagnostic["returncode"] == -9
    assert not hasattr(primary, "_vcscore_interrupted_child")
    assert primary._vcscore_interrupted_pipes == (pending,)
    assert diagnostic["pipe_retry_owner"] == "error._vcscore_interrupted_pipes"
    assert diagnostic["secondary_errors"] == [
        {"phase": "child_pipe_close", "pipe": "stdout", "type": "OSError", "message": "stdout pipe close failed"}
    ]
    pending.close = lambda: setattr(pending, "closed", True)
    primary._vcscore_interrupted_pipes[0].close()
    assert pending.closed
