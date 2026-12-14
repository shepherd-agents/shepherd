"""Lane C named-binding decisions, exercised on the component without a workspace.

:class:`NamedBindings` owns ``name -> realpath(root)`` and ``name -> GitRepo`` and the decisions over
them: name validation, relative-root resolution, realpath normalization, workspace containment,
bind-time disjointness, the owner's open check, lookup, and the run-time ``bindings=`` resolution that
hands recorded roots to the multi-binding path. Its inputs are a workspace location, an open check and
a handle-acquisition callable, so every decision runs here against plain directories and a recording
owner. The facade witnesses stay in ``test_lane_c_bind.py`` and ``test_lane_c_run.py``.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from shepherd_runtime.nucleus import GitRepo, GitRepoBasis

from shepherd_dialect.workspace_control import ShepherdWorkspace
from shepherd_dialect.workspace_control.errors import WorkspaceControlError
from shepherd_dialect.workspace_control.named_bindings import NamedBindings

if TYPE_CHECKING:
    from pathlib import Path


def _handle(name: str, *, head: str = "h") -> GitRepo:
    basis = GitRepoBasis(world_oid="w", store_id="s", resource_id="r", head=head)
    return GitRepo(binding=name, basis=basis, authority=frozenset({"read", "write"}))


class _Owner:
    """Stands in for the composing facade: an open flag and a log of acquired handle names."""

    def __init__(self) -> None:
        self.closed = False
        self.acquired: list[str] = []

    def ensure_open(self, operation: str) -> None:
        if self.closed:
            raise WorkspaceControlError(f"cannot {operation}: the owner is closed")

    def acquire(self, name: str) -> GitRepo:
        self.acquired.append(name)
        return _handle(name)


def _bindings(workspace_path: Path | None, owner: _Owner | None = None) -> tuple[NamedBindings, _Owner]:
    owner = owner or _Owner()
    component = NamedBindings(
        workspace_path=workspace_path, ensure_open=owner.ensure_open, acquire_handle=owner.acquire
    )
    return component, owner


# --- bind ----------------------------------------------------------------------------------------


def test_bind_records_the_realpath_root_and_serves_the_acquired_handle(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    bindings, owner = _bindings(tmp_path)

    backend = bindings.bind(root="backend", name="backend")

    assert owner.acquired == ["backend"]
    assert backend == _handle("backend")
    assert bindings.lookup("backend") is backend
    assert bindings.roots_for({"backend": backend}) == {"backend": os.path.realpath(str(tmp_path / "backend"))}


def test_an_absolute_root_inside_the_workspace_is_bound(tmp_path: Path) -> None:
    bindings, _ = _bindings(tmp_path)

    docs = bindings.bind(root=tmp_path / "docs", name="docs")

    assert bindings.roots_for({"docs": docs}) == {"docs": os.path.realpath(str(tmp_path / "docs"))}


def test_a_failed_acquisition_records_nothing_and_the_bind_can_be_retried(tmp_path: Path) -> None:
    owner = _Owner()
    attempts: list[str] = []

    def acquire_failing_once(name: str) -> GitRepo:
        attempts.append(name)
        if len(attempts) == 1:
            raise WorkspaceControlError("acquisition failed")
        return owner.acquire(name)

    bindings = NamedBindings(
        workspace_path=tmp_path, ensure_open=owner.ensure_open, acquire_handle=acquire_failing_once
    )

    with pytest.raises(WorkspaceControlError, match="acquisition failed"):
        bindings.bind(root="backend", name="backend")
    # neither the root nor the handle is recorded, so the name is neither served nor resolvable
    with pytest.raises(WorkspaceControlError, match="no bound GitRepo named"):
        bindings.lookup("backend")
    with pytest.raises(WorkspaceControlError, match="not bound on this workspace"):
        bindings.roots_for({"backend": _handle("backend")})

    # and the same bind succeeds on retry rather than failing "already bound"
    backend = bindings.bind(root="backend", name="backend")
    assert attempts == ["backend", "backend"]
    assert bindings.lookup("backend") is backend
    assert bindings.roots_for({"backend": backend}) == {"backend": os.path.realpath(str(tmp_path / "backend"))}


def test_reserved_and_empty_binding_names_are_refused(tmp_path: Path) -> None:
    bindings, owner = _bindings(tmp_path)
    with pytest.raises(WorkspaceControlError, match="invalid binding name"):
        bindings.bind(root="backend", name="workspace")  # reserved: the selected-binding name
    with pytest.raises(WorkspaceControlError, match="invalid binding name"):
        bindings.bind(root="backend", name="")
    assert owner.acquired == []


def test_a_duplicate_binding_name_is_refused(tmp_path: Path) -> None:
    bindings, owner = _bindings(tmp_path)
    bindings.bind(root="backend", name="backend")
    with pytest.raises(WorkspaceControlError, match="already bound"):
        bindings.bind(root="other", name="backend")
    assert owner.acquired == ["backend"]


def test_a_root_outside_the_workspace_is_refused(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    bindings, owner = _bindings(workspace)
    with pytest.raises(WorkspaceControlError, match="outside the workspace"):
        bindings.bind(root="/etc", name="etc")
    with pytest.raises(WorkspaceControlError, match="outside the workspace"):
        bindings.bind(root="../sibling", name="sibling")  # relative, but resolves outside
    assert owner.acquired == []


def test_a_symlinked_root_is_recorded_as_its_realpath_and_its_alias_is_refused(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "backend", target_is_directory=True)
    bindings, _ = _bindings(tmp_path)

    backend = bindings.bind(root="link", name="backend")

    # the recorded root is the symlink target's realpath, not the spelled path
    assert bindings.roots_for({"backend": backend}) == {"backend": os.path.realpath(str(tmp_path / "backend"))}
    # the same directory under its real name is an alias of a bound root: disjointness refuses it
    with pytest.raises(WorkspaceControlError, match=r"overlap|alias|nest"):
        bindings.bind(root="backend", name="alias")


def test_a_symlink_escaping_the_workspace_is_refused_by_realpath_containment(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    bindings, owner = _bindings(workspace)

    with pytest.raises(WorkspaceControlError, match="outside the workspace"):
        bindings.bind(root="escape", name="escape")
    assert owner.acquired == []
    with pytest.raises(WorkspaceControlError, match="no bound GitRepo named"):
        bindings.lookup("escape")


def test_nested_and_identical_roots_are_refused_at_bind_time(tmp_path: Path) -> None:
    bindings, owner = _bindings(tmp_path)
    bindings.bind(root="backend", name="backend")
    with pytest.raises(WorkspaceControlError, match=r"overlap|alias|nest"):
        bindings.bind(root="backend/vendor", name="vendor")  # nested child = sub-root = Tier-3
    with pytest.raises(WorkspaceControlError, match=r"overlap|alias|nest"):
        bindings.bind(root="backend", name="backend2")  # identical root
    with pytest.raises(WorkspaceControlError, match=r"overlap|alias|nest"):
        bindings.bind(root=".", name="everything")  # the workspace root contains the bound root
    assert owner.acquired == ["backend"]


_NO_LOCATION = "named bindings require a workspace location"


@pytest.mark.parametrize(
    ("root", "name"),
    [
        ("backend", "backend"),  # relative: nothing to resolve it against
        ("{tmp}/backend", "backend"),  # absolute, inside what would be a workspace
        ("/etc", "etc"),  # absolute, outside any workspace
        ("backend", ""),  # the location refusal comes before any other bind decision
    ],
    ids=["relative", "absolute", "absolute-outside", "invalid-name"],
)
def test_without_a_workspace_location_every_bind_is_refused(tmp_path: Path, root: str, name: str) -> None:
    # Operator decision (dcx, 2026-09-28): binding requires a workspace location. Before it, an
    # absolute root skipped containment when the location was None and was recorded unchecked.
    bindings, owner = _bindings(None)
    with pytest.raises(WorkspaceControlError, match=_NO_LOCATION):
        bindings.bind(root=root.format(tmp=tmp_path), name=name)
    assert owner.acquired == []
    with pytest.raises(WorkspaceControlError, match="no bound GitRepo named"):
        bindings.lookup(name or "backend")


def test_a_facade_built_without_a_workspace_path_refuses_every_bind(tmp_path: Path) -> None:
    # The facade hands the component its own location, so a path-less facade binds nothing.
    ws = ShepherdWorkspace(object(), workspace_path=None)
    for root in ("backend", tmp_path / "backend", "/etc"):
        with pytest.raises(WorkspaceControlError, match=_NO_LOCATION):
            ws.bind(root=root, name="backend")


# --- the owner's open check and lookup -----------------------------------------------------------


def test_bind_and_lookup_are_refused_once_the_owner_is_closed(tmp_path: Path) -> None:
    bindings, owner = _bindings(tmp_path)
    bindings.bind(root="backend", name="backend")
    owner.closed = True

    with pytest.raises(WorkspaceControlError, match=r"cannot bind a GitRepo: the owner is closed"):
        bindings.bind(root="docs", name="docs")
    # a name bound before close is not served after it either
    with pytest.raises(WorkspaceControlError, match=r"cannot look up a bound GitRepo: the owner is closed"):
        bindings.lookup("backend")
    assert owner.acquired == ["backend"]


def test_an_unknown_name_lookup_is_refused(tmp_path: Path) -> None:
    bindings, _ = _bindings(tmp_path)
    with pytest.raises(WorkspaceControlError, match="no bound GitRepo named"):
        bindings.lookup("nope")


# --- run-time resolution: bindings= -> recorded roots --------------------------------------------


def test_roots_for_hands_over_exactly_the_recorded_roots(tmp_path: Path) -> None:
    bindings, _ = _bindings(tmp_path)
    # Roots whose basenames differ from the binding names, so only the record can satisfy this.
    backend = bindings.bind(root="svc/be", name="backend")
    docs = bindings.bind(root="pages", name="docs")

    expected = {
        "backend": os.path.realpath(str(tmp_path / "svc" / "be")),
        "docs": os.path.realpath(str(tmp_path / "pages")),
    }
    assert bindings.roots_for({"backend": backend, "docs": docs}) == expected
    # the returned map is a copy, not the record, whether the request names every binding or a subset
    full = bindings.roots_for({"backend": backend, "docs": docs})
    full["backend"] = "/elsewhere"
    del full["docs"]
    assert bindings.roots_for({"backend": backend, "docs": docs}) == expected
    roots = bindings.roots_for({"docs": docs})
    roots["docs"] = "/elsewhere"
    assert bindings.roots_for({"docs": docs}) == {"docs": expected["docs"]}


def test_roots_for_refuses_an_unbound_name(tmp_path: Path) -> None:
    bindings, _ = _bindings(tmp_path)
    with pytest.raises(WorkspaceControlError, match="not bound on this workspace"):
        bindings.roots_for({"backend": _handle("backend")})


@pytest.mark.parametrize(
    "foreign",
    [
        _handle("workspace"),  # a raw git_repo()-shaped handle
        _handle("docs"),  # a handle bound under another name
        _handle("backend", head="other"),
        replace(_handle("backend"), basis=replace(_handle("backend").basis, world_oid="other")),
        replace(_handle("backend"), basis=replace(_handle("backend").basis, store_id="other")),
        replace(_handle("backend"), basis=replace(_handle("backend").basis, resource_id="other")),
        _handle("backend").readonly(),
    ],
    ids=["selected-workspace", "other-name", "other-head", "other-world", "other-store", "other-resource", "readonly"],
)
def test_roots_for_refuses_a_handle_that_is_not_the_one_bound_under_its_name(tmp_path: Path, foreign: GitRepo) -> None:
    bindings, owner = _bindings(tmp_path)
    backend = bindings.bind(root="svc/be", name="backend")
    docs = bindings.bind(root="pages", name="docs")
    expected = {
        "backend": os.path.realpath(str(tmp_path / "svc" / "be")),
        "docs": os.path.realpath(str(tmp_path / "pages")),
    }
    equal = replace(backend, basis=replace(backend.basis))
    assert equal is not backend
    assert equal.basis is not backend.basis
    assert equal == backend

    with pytest.raises(WorkspaceControlError, match="not a handle this workspace bound under that name"):
        bindings.roots_for({"backend": foreign})
    assert bindings.lookup("backend") is backend
    assert bindings.roots_for({"backend": backend}) == {"backend": expected["backend"]}
    assert bindings.roots_for({"backend": equal}) == {"backend": expected["backend"]}

    # Dict insertion order makes the valid entry resolve before the foreign value is refused.
    # A later successful request must still return both original roots and acquired handles.
    with pytest.raises(WorkspaceControlError, match="not a handle this workspace bound under that name"):
        bindings.roots_for({"docs": docs, "backend": foreign})
    assert bindings.lookup("backend") is backend
    assert bindings.lookup("docs") is docs
    assert bindings.roots_for({"backend": backend, "docs": docs}) == expected
    assert bindings.roots_for({"docs": replace(docs), "backend": equal}) == expected
    assert owner.acquired == ["backend", "docs"]


def test_roots_for_accepts_a_value_equal_handle(tmp_path: Path) -> None:
    # Recorded decision: GitRepo is a frozen value noun ("GitRepo is always a value", P-030), so an
    # equal handle that is not the bound object is the same grant and resolves to the recorded root.
    bindings, _ = _bindings(tmp_path)
    backend = bindings.bind(root="backend", name="backend")
    equal = replace(backend)
    assert equal is not backend

    assert bindings.roots_for({"backend": equal}) == {"backend": os.path.realpath(str(tmp_path / "backend"))}


@pytest.mark.parametrize("value", [{}, "not-a-mapping", [("backend", None)]], ids=["empty", "string", "pairs"])
def test_roots_for_requires_a_non_empty_mapping(tmp_path: Path, value: object) -> None:
    bindings, _ = _bindings(tmp_path)
    with pytest.raises(WorkspaceControlError, match="bindings= must be a non-empty mapping"):
        bindings.roots_for(value)  # type: ignore[arg-type]
