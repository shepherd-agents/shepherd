"""Lane C, LC-1: named multi-binding acquisition (``ws.bind`` / ``ws[name]``) through the facade.

The binding decisions (names, root resolution and realpath normalization, containment, bind-time
disjointness, the open check, lookup) are exercised on the component in
``test_lane_c_named_bindings.py``. These are facade witnesses: ``ShepherdWorkspace`` hands the
component its workspace location, its open check and a handle acquisition over its ``mg``, and
delegates ``bind`` and ``ws[name]``. They run everywhere and fail closed *before* any carrier work,
except the workspace-backed happy path (named handles over a real selected binding), which is
macOS-gated (clonefile carrier), matching the v0.1.x support matrix.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from shepherd_dialect.workspace_control import ShepherdWorkspace
from shepherd_dialect.workspace_control.errors import WorkspaceControlError

if TYPE_CHECKING:
    from pathlib import Path

_macos = pytest.mark.skipif(sys.platform != "darwin", reason="clonefile carrier is macOS-only")


def _inert_workspace(workspace_path: Path) -> ShepherdWorkspace:
    """An ``ShepherdWorkspace`` with an inert ``mg`` — enough for the pre-carrier validation paths,
    which all fail closed before ``named_subroot_git_repo`` touches the substrate.

    A bind that passes every check still raises ``WorkspaceControlError`` here, from the inert
    ``mg`` inside ``named_subroot_git_repo``; every refusal test must therefore ``match=`` its own
    message, or a removed check goes unnoticed."""
    return ShepherdWorkspace(object(), workspace_path=workspace_path)


# --- facade wiring that fails closed before any carrier work (cross-platform) ---------------------


def test_bind_root_outside_workspace_fails_closed(tmp_path: Path) -> None:
    ws = _inert_workspace(tmp_path)
    with pytest.raises(WorkspaceControlError, match="outside the workspace"):
        ws.bind(root="/etc", name="etc")


def test_unknown_getitem_fails_closed(tmp_path: Path) -> None:
    ws = _inert_workspace(tmp_path)
    with pytest.raises(WorkspaceControlError, match="no bound GitRepo named"):
        _ = ws["nope"]


# --- bind/lookup semantics that need a hydrated handle but no carrier ----------------------------


def _hydrating_workspace(workspace_path: Path) -> ShepherdWorkspace:
    """An ``ShepherdWorkspace`` whose ``mg`` answers only what ``named_subroot_git_repo`` reads, so a
    real ``bind`` completes (root recorded, handle returned) without any carrier or preparation."""
    from types import SimpleNamespace

    class HydratingCore:
        def world_oid(self) -> str:
            return "world-1"

        def read_selected_binding_revision_with_head(self, binding: str) -> SimpleNamespace:
            return SimpleNamespace(binding=binding, store_id="store-1", resource_id="resource-1", head="head-1")

        def deactivate(self) -> None:
            return None

    return ShepherdWorkspace(HydratingCore(), workspace_path=workspace_path)


def test_bind_hydrates_the_handle_over_the_workspace_and_serves_it_by_name(tmp_path: Path) -> None:
    from shepherd_runtime.nucleus import GitRepoBasis

    (tmp_path / "backend").mkdir()
    ws = _hydrating_workspace(tmp_path)

    backend = ws.bind(root="backend", name="backend")  # relative: resolved against the facade's location

    # the handle is acquired over this workspace's `mg` (the selected basis) under the bound name
    assert backend.binding == "backend"
    assert backend.basis == GitRepoBasis(
        world_oid="world-1", store_id="store-1", resource_id="resource-1", head="head-1"
    )
    assert backend.authority == frozenset({"read", "write"})
    assert ws["backend"] is backend


def test_bind_and_lookup_are_refused_on_a_closed_workspace(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "docs").mkdir()
    ws = _hydrating_workspace(tmp_path)
    ws.bind(root="backend", name="backend")
    ws.close()

    with pytest.raises(WorkspaceControlError, match=r"facade is closed.*reacquire"):
        ws.bind(root="docs", name="docs")
    # a name bound before close is not served after it either
    with pytest.raises(WorkspaceControlError, match=r"facade is closed.*reacquire"):
        _ = ws["backend"]


# --- workspace-backed happy path (macOS: clonefile carrier) --------------------------------------


def _make_workspace(root: Path) -> ShepherdWorkspace:
    from vcs_core import FilesystemSubstrate, MarkerSubstrate, Store, VcsCore, build_builtin_substrate_context
    from vcs_core.runtime_substrate import TaskTraceSubstrateDriver

    from shepherd_dialect.run_driver import ShepherdRunDriver
    from shepherd_dialect.workspace_control import (
        ShepherdRunLedgerDriver,
        ShepherdTaskArtifactDriver,
        ShepherdTaskLedgerDriver,
    )

    root.mkdir(parents=True, exist_ok=True)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store=store, workspace=root, config={"backend": "clonefile"})
    mg = VcsCore(
        str(root),
        substrates=[
            MarkerSubstrate(context),
            FilesystemSubstrate(context),
            TaskTraceSubstrateDriver(),
            ShepherdTaskLedgerDriver(),
            ShepherdTaskArtifactDriver(),
            ShepherdRunLedgerDriver(),
            ShepherdRunDriver(),
        ],
        store=store,
    )
    mg.activate()
    return ShepherdWorkspace(mg, trace_store_path=root / ".vcscore" / "shepherd" / "trace.sqlite", workspace_path=root)


def _seed_selected(ws: ShepherdWorkspace) -> None:

    ws.mg.exec("filesystem", "write", scope=ws.mg.ground, path="base.txt", content=b"base\n")


@_macos
def test_bind_two_disjoint_subroots_returns_named_handles(tmp_path: Path) -> None:
    from shepherd_runtime.nucleus import GitRepo

    ws = _make_workspace(tmp_path / "wc")
    try:
        _seed_selected(ws)
        (ws.workspace_path / "docs").mkdir()
        (ws.workspace_path / "backend").mkdir()

        docs = ws.bind(root="docs", name="docs")
        backend = ws.bind(root="backend", name="backend")

        assert isinstance(docs, GitRepo)
        assert isinstance(backend, GitRepo)
        # distinct binding names; full declared authority (per-parameter grants clamp at spawn)
        assert docs.binding == "docs"
        assert backend.binding == "backend"
        assert docs.authority == frozenset({"read", "write"})
        # whole-workspace custody ⇒ shared basis; the *name* + recorded root distinguish the view
        assert docs.basis == backend.basis
        # ws[name] round-trips to the exact handle
        assert ws["docs"] is docs
        assert ws["backend"] is backend
        # single-binding git_repo() is unchanged / additive
        assert ws.git_repo().binding == "workspace"
    finally:
        ws.close()


@_macos
def test_overlapping_bind_over_real_workspace_fails_at_bind_time(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path / "wc")
    try:
        _seed_selected(ws)
        (ws.workspace_path / "backend").mkdir()
        ws.bind(root="backend", name="backend")
        with pytest.raises(WorkspaceControlError):
            ws.bind(root="backend/vendor", name="vendor")
    finally:
        ws.close()
