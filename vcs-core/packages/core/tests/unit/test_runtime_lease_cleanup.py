# under-test: vcs_core._runtime_lease_cleanup
"""A lost close receipt cannot grant authority over a reused descriptor."""

from __future__ import annotations

import fcntl
import os
from contextlib import suppress

import pytest
from vcs_core import _runtime_lease_cleanup as cleanup


@pytest.mark.parametrize("reopen_before_observation", [False, True])
def test_lost_close_receipt_preserves_new_same_file_owner(tmp_path, monkeypatch, reopen_before_observation) -> None:
    path = tmp_path / "runtime.lock"
    original = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    owner = cleanup.RuntimeLockCleanup(original)
    primary = KeyboardInterrupt("launch interrupted")
    real_close = os.close
    later = None

    def replace_descriptor():
        nonlocal later
        later = os.open(path, os.O_RDWR)
        assert later == original
        fcntl.flock(later, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def lost_receipt(fd):
        real_close(fd)
        if reopen_before_observation:
            replace_descriptor()
        raise OSError("close receipt lost")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(cleanup.os, "close", lost_receipt)
            owner.release(primary)
        if not reopen_before_observation:
            replace_descriptor()
        if reopen_before_observation:
            with pytest.raises(RuntimeError, match="ambiguous"):
                owner.close()
        else:
            owner.close()
        assert later is not None
        os.fstat(later)
        other = os.open(path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
        finally:
            real_close(other)
    finally:
        with suppress(OSError):
            real_close(original)


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit])
def test_close_observation_interrupt_cannot_replace_primary(tmp_path, monkeypatch, kind) -> None:
    fd = os.open(tmp_path / "runtime.lock", os.O_CREAT | os.O_RDWR, 0o600)
    owner = cleanup.RuntimeLockCleanup(fd)
    primary = KeyboardInterrupt("first launch interruption")
    real_close = os.close

    def close(_fd):
        raise OSError("close unavailable")

    def observe(_fd):
        raise kind("close observation interrupted")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(cleanup.os, "close", close)
            fault.setattr(cleanup.os, "fstat", observe)
            owner.release(primary)
        evidence = primary._vcscore_runtime_lease_cleanup
        assert evidence["state"] == "cleanup_pending"
        assert evidence["secondary_errors"][-1]["type"] == kind.__name__
        with pytest.raises(RuntimeError, match="ambiguous"):
            owner.close()
    finally:
        real_close(fd)
