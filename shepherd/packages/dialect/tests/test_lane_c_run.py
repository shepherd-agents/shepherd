"""Lane C, LC-2: ``workspace.run(bindings=...)`` public surface + the fail-closed handle guard.

These exercise run-target resolution through the facade — mutual exclusion (`repo` xor `bindings`)
and the guard that a `bindings` handle must equal the one *this* workspace's `ws.bind` bound under that
name (the guard's decisions are exercised on the component in ``test_lane_c_named_bindings.py``). All of
this resolves before any carrier work, so the suite runs cross-platform on an inert workspace whose `mg`
also hydrates the handles a real `ws.bind` returns. The LC-2 fence is gone
(LC-4 unfenced the path): a *validated* multi-binding run now proceeds to per-binding staging +
jail-enforced execution — that positive path is covered end-to-end by the deny-closed acceptance
gate (``test_lane_c_acceptance_gate.py``), which needs a real substrate + jail.
"""

from __future__ import annotations

import os
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from shepherd_runtime.nucleus import GitRepo, GitRepoBasis
from support.prepared_records import task_version

from shepherd_dialect.workspace_control import ShepherdWorkspace
from shepherd_dialect.workspace_control.errors import WorkspaceControlError
from shepherd_dialect.workspace_control.prepared_task_records import LEDGER_SCHEMA

if TYPE_CHECKING:
    from pathlib import Path

_TASK = "spike.lanec.two_repo"


def _needs_repo(repo: GitRepo) -> None:
    """An inert handle-bearing declaration, not a value-only task."""


def _inert(ws_path: Path) -> ShepherdWorkspace:
    """An ``ShepherdWorkspace`` with an inert ``mg`` — enough for run-target resolution, which fails
    closed (or hands to LC-3) before ``_run_retained_workspace`` touches the substrate. It also answers
    what ``named_subroot_git_repo`` reads, so a real ``ws.bind`` completes without a carrier."""

    class InertCore:
        def read_selected_binding_revision(self, binding: str, *, scope: object = None) -> dict:
            assert binding == "shepherd.tasks"
            return {"schema": LEDGER_SCHEMA, "tasks": {_TASK: [task_version(_TASK, body=_needs_repo).to_json()]}}

        def world_oid(self) -> str:
            return "world-1"

        def read_selected_binding_revision_with_head(self, binding: str) -> SimpleNamespace:
            return SimpleNamespace(binding=binding, store_id="store-1", resource_id="resource-1", head="head-1")

    return ShepherdWorkspace(InertCore(), workspace_path=ws_path)


def _fake_handle(name: str) -> GitRepo:
    basis = GitRepoBasis(world_oid="w", store_id="s", resource_id="r", head="h")
    return GitRepo(binding=name, basis=basis, authority=frozenset({"read", "write"}))


def test_run_requires_exactly_one_of_repo_or_bindings(tmp_path: Path) -> None:
    ws = _inert(tmp_path)
    with pytest.raises(WorkspaceControlError, match="exactly one"):
        ws.run(_TASK)  # neither
    handle = _fake_handle("workspace")
    with pytest.raises(WorkspaceControlError, match="exactly one"):
        ws.run(_TASK, repo=handle, bindings={"backend": handle})  # both


def test_run_empty_bindings_fails_closed(tmp_path: Path) -> None:
    ws = _inert(tmp_path)
    with pytest.raises(WorkspaceControlError, match="non-empty"):
        ws.run(_TASK, bindings={})


def test_run_bindings_unbound_name_fails_closed(tmp_path: Path) -> None:
    ws = _inert(tmp_path)
    handle = _fake_handle("backend")
    with pytest.raises(WorkspaceControlError, match="not bound on this workspace"):
        ws.run(_TASK, bindings={"backend": handle})  # 'backend' was never ws.bind'd


def test_run_bindings_foreign_handle_fails_closed(tmp_path: Path) -> None:
    ws = _inert(tmp_path)
    ws.bind(root="backend", name="backend")
    foreign = _fake_handle("workspace")  # e.g. a raw git_repo() handle, or one at another basis
    with pytest.raises(WorkspaceControlError, match="not a handle this workspace bound under that name"):
        ws.run(_TASK, bindings={"backend": foreign})  # right key, wrong handle → never run unconfined


def test_run_valid_bindings_no_longer_hits_the_lc2_fence(tmp_path: Path) -> None:
    ws = _inert(tmp_path)
    backend = ws.bind(root="backend", name="backend")
    docs = ws.bind(root="docs", name="docs")
    # LC-4 unfenced the path: a validated multi-binding run proceeds past run-target resolution into
    # per-binding staging/execution (which the inert `mg` cannot serve, so it raises there — NOT the
    # removed "not wired yet (LC-3)" fence). The positive jailed path lives in the acceptance gate.
    with pytest.raises(Exception) as excinfo:
        ws.run(_TASK, bindings={"backend": backend, "docs": docs})
    assert "not wired yet" not in str(excinfo.value)
    assert "LC-3" not in str(excinfo.value)


def test_workspace_task_run_has_bindings_parity(tmp_path: Path) -> None:
    ws = _inert(tmp_path)
    ws.bind(root="backend", name="backend")
    task = ws.tasks.task(_TASK)
    # WorkspaceTask.run mirrors ShepherdWorkspace.run: the same exactly-one mutual-exclusion rule,
    # enforced fail-closed before any substrate work.
    with pytest.raises(WorkspaceControlError, match="exactly one"):
        task.run()


def test_run_hands_the_recorded_roots_to_the_multi_binding_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _inert(tmp_path)
    (tmp_path / "pages").mkdir()
    (tmp_path / "site").symlink_to(tmp_path / "pages", target_is_directory=True)
    # Roots whose basenames differ from the binding names, so only the recorded map can satisfy
    # the assertion (not a root re-derived from the name); `docs` is bound through a symlink.
    backend = ws.bind(root="svc/be", name="backend")
    docs = ws.bind(root="site", name="docs")
    captured: dict[str, object] = {}
    sentinel = object()

    def _capture(task_ref: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(ws, "_run_retained_multi_binding_workspace", _capture)

    # A validated bindings= run reaches the per-binding path with exactly the roots recorded at
    # bind time (name -> realpath).
    expected = {
        "backend": os.path.realpath(str(tmp_path / "svc" / "be")),
        "docs": os.path.realpath(str(tmp_path / "pages")),
    }
    assert ws.run(_TASK, bindings={"backend": backend, "docs": docs}) is sentinel
    assert captured["binding_roots"] == expected
    # GitRepo is a value: an equal handle that is not the bound object hands over the same roots.
    captured.clear()
    assert ws.run(_TASK, bindings={"backend": replace(backend), "docs": replace(docs)}) is sentinel
    assert captured["binding_roots"] == expected
