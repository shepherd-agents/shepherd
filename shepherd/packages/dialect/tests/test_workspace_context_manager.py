"""Workspace facade lifecycle ergonomics."""

from __future__ import annotations

import logging

import pytest

from shepherd_dialect.workspace_control import ShepherdWorkspace, WorkspaceControlError


class FakeMg:
    def __init__(self, *, close_error: Exception | None = None) -> None:
        self.close_error = close_error
        self.deactivate_calls = 0

    def deactivate(self) -> None:
        self.deactivate_calls += 1
        if self.close_error is not None:
            raise self.close_error


def test_workspace_context_manager_returns_self_and_closes() -> None:
    mg = FakeMg()
    ws = ShepherdWorkspace(mg)

    with ws as entered:
        assert entered is ws
        assert not ws.closed

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_workspace_close_is_idempotent() -> None:
    mg = FakeMg()
    ws = ShepherdWorkspace(mg)

    ws.close()
    ws.close()

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_workspace_context_closes_and_preserves_body_exception() -> None:
    mg = FakeMg()
    ws = ShepherdWorkspace(mg)

    with pytest.raises(ValueError, match="body failed"), ws:
        raise ValueError("body failed")

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_workspace_context_close_failure_does_not_mask_body_exception(caplog: pytest.LogCaptureFixture) -> None:
    mg = FakeMg(close_error=RuntimeError("close failed"))
    ws = ShepherdWorkspace(mg)

    with (
        caplog.at_level(logging.WARNING, logger="shepherd_dialect.workspace_control.workspace"),
        pytest.raises(ValueError, match="body failed") as exc_info,
        ws,
    ):
        raise ValueError("body failed")

    assert ws.closed
    assert mg.deactivate_calls == 1
    assert "close() also failed" in "\n".join(getattr(exc_info.value, "__notes__", ()))
    assert "close() failed during exception cleanup" in caplog.text
    mg.close_error = None
    ws.close()
    ws.close()
    assert mg.deactivate_calls == 2


def test_workspace_context_close_failure_without_body_exception_propagates() -> None:
    mg = FakeMg(close_error=RuntimeError("close failed"))
    ws = ShepherdWorkspace(mg)

    with pytest.raises(RuntimeError, match="close failed"), ws:
        pass

    assert ws.closed
    assert mg.deactivate_calls == 1


def test_closed_workspace_mutation_surfaces_reopen_remedy() -> None:
    ws = ShepherdWorkspace(FakeMg())
    ws.close()

    with pytest.raises(WorkspaceControlError, match=r"facade is closed.*reacquire"):
        ws.release(object())  # type: ignore[arg-type]


@pytest.mark.parametrize("fail_body", [True, False])
def test_substrate_cleanup_retries_only_failed_owner(tmp_path, monkeypatch, fail_body):
    """An actual host must preserve a failed substrate and the primary body error."""
    from shepherd_dialect.host_bootstrap import initialize_workspace

    initialize_workspace(tmp_path)
    ws = ShepherdWorkspace.discover(tmp_path)
    first, second = ws.mg.lifecycle_substrates[:2]
    calls = []
    deactivate_first = first.deactivate
    deactivate_second = second.deactivate

    def fail_once():
        calls.append("first")
        if calls.count("first") == 1:
            raise RuntimeError("fixture cleanup")
        deactivate_first()

    def cleanup():
        calls.append("second")
        deactivate_second()

    monkeypatch.setattr(first, "deactivate", fail_once)
    monkeypatch.setattr(second, "deactivate", cleanup)
    with pytest.raises(ValueError if fail_body else RuntimeError) as failure, ws:
        if fail_body:
            raise ValueError("fixture body")
    if fail_body:
        assert str(failure.value) == "fixture body"
        assert "fixture cleanup" in str(failure.value.__notes__)
    else:
        assert str(failure.value) == "fixture cleanup"
    assert (tmp_path / ".vcscore/session.lock").exists()
    ws.close()
    ws.close()
    assert calls == ["second", "first", "first"]
    with ShepherdWorkspace.discover(tmp_path) as reopened:
        assert not reopened.closed
