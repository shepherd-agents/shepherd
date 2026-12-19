"""Named-binding ownership for the workspace-control facade (Lane C, LC-1/LC-2).

Beside its single selected ``git_repo()`` binding, a workspace can hold named, disjoint sub-root
``GitRepo`` bindings. :class:`NamedBindings` owns their state and the decisions over it:

* ``name -> realpath(root)`` — the ``binding_roots`` map the multi-binding run path lowers to
  per-binding jail confinement and in-body handle authority (LC-2/LC-3);
* ``name -> GitRepo`` — the handle each :meth:`NamedBindings.bind` returned, served back by name.

It receives only what those decisions read: the workspace location (relative-root resolution and
containment), the owner's open check, and a ``name -> GitRepo`` handle-acquisition callable. It never
holds the workspace. ``ShepherdWorkspace`` composes it and delegates ``bind``, ``ws[name]`` and the
``bindings=`` resolution of ``run`` to it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from shepherd_dialect.confinement import OverlappingBoundRootsError, validate_disjoint_roots
from shepherd_dialect.workspace_control.errors import WorkspaceControlError
from shepherd_dialect.workspace_control.gitrepo_handles import WORKSPACE_GIT_REPO_BINDING

if TYPE_CHECKING:
    from shepherd_runtime.nucleus import GitRepo


class NamedBindings:
    """The named sub-root ``GitRepo`` bindings of one workspace: bind, look up, resolve for a run.

    ``workspace_path`` is the workspace location that relative roots resolve against and that every
    bound root must lie inside. Binding requires it: without a location every bind is refused, relative
    or absolute, so no root is ever recorded unchecked for containment (``dcx``, 2026-09-28). A
    location-less owner can still look names up and resolve ``bindings=``; nothing is bound to find.
    ``ensure_open(operation)`` raises when the owning workspace is closed; :meth:`bind` and
    :meth:`lookup` call it first. ``acquire_handle(name)`` hydrates the binding's ``GitRepo`` value;
    it is called only after every bind check has passed.
    """

    def __init__(
        self,
        *,
        workspace_path: Path | None,
        ensure_open: Callable[[str], None],
        acquire_handle: Callable[[str], GitRepo],
    ) -> None:
        self._workspace_path = workspace_path
        self._ensure_open = ensure_open
        self._acquire_handle = acquire_handle
        self._roots: dict[str, str] = {}
        self._handles: dict[str, GitRepo] = {}

    def bind(self, *, root: str | Path, name: str) -> GitRepo:
        """Record ``name -> realpath(root)`` and return the binding's acquired ``GitRepo``.

        Refused, before any handle is acquired: a closed owner, any bind without a workspace
        location, an empty or reserved name (the selected ``workspace`` binding), a name already
        bound, a root whose realpath lies outside the workspace, and a root that equals, contains,
        is contained by or filesystem-aliases an existing bound root. A nested root is sub-root
        semantics (Tier-3), so disjointness is enforced here, at bind time, with the same validator
        the confinement lowering uses.
        """
        self._ensure_open("bind a GitRepo")
        workspace_path = self._workspace_path
        if workspace_path is None:
            raise WorkspaceControlError(
                "cannot bind a GitRepo: named bindings require a workspace location, and this workspace "
                "was opened without a workspace path"
            )
        if not name or name == WORKSPACE_GIT_REPO_BINDING:
            raise WorkspaceControlError(f"invalid binding name {name!r}")
        if name in self._roots:
            raise WorkspaceControlError(f"binding {name!r} is already bound")

        root_path = Path(root)
        if not root_path.is_absolute():
            root_path = workspace_path / root_path
        resolved = os.path.realpath(str(root_path))

        ws_real = os.path.realpath(str(workspace_path))
        if resolved != ws_real and not Path(resolved).is_relative_to(ws_real):
            raise WorkspaceControlError(f"bind root {resolved!r} is outside the workspace {ws_real!r}")

        # Disjoint validation across all bound roots — the §4 precondition, enforced at bind time
        # (not only at lowering). Reuses the confinement validator so the two agree.
        try:
            validate_disjoint_roots([*self._roots.values(), resolved])
        except OverlappingBoundRootsError as exc:
            raise WorkspaceControlError(str(exc)) from exc

        handle = self._acquire_handle(name)
        self._roots[name] = resolved
        self._handles[name] = handle
        return handle

    def lookup(self, name: str) -> GitRepo:
        """Return the handle bound under ``name``; refused when closed or never bound."""
        self._ensure_open("look up a bound GitRepo")
        try:
            return self._handles[name]
        except KeyError:
            raise WorkspaceControlError(f"no bound GitRepo named {name!r}") from None

    def roots_for(self, bindings: Mapping[str, GitRepo]) -> dict[str, str]:
        """Validate a run's ``bindings=`` and return its ``name -> realpath(root)`` map.

        Every name must have been bound here, and every handle must equal the handle bound under
        that name. Equality is value equality: ``GitRepo`` is a frozen value noun ("GitRepo is always
        a value", P-030), so an equal handle carries the same binding, basis and authority, and the
        root always comes from this record, never from the handle. A raw ``git_repo()`` handle, a
        handle bound under another name, or one at another basis fails closed, so a run never
        proceeds unconfined against an unrecognized binding. The open check is the caller's.
        """
        if not isinstance(bindings, Mapping):
            raise WorkspaceControlError("bindings= must be a non-empty mapping of name -> GitRepo")
        if not bindings:
            raise WorkspaceControlError("bindings= must be a non-empty mapping of name -> GitRepo")
        roots: dict[str, str] = {}
        for name, handle in bindings.items():
            bound = self._handles.get(name)
            if bound is None:
                raise WorkspaceControlError(
                    f"binding {name!r} is not bound on this workspace; call ws.bind(root=..., name={name!r}) first"
                )
            if handle is not bound and handle != bound:
                raise WorkspaceControlError(
                    f"the handle passed for binding {name!r} is not a handle this workspace bound under that name"
                )
            roots[name] = self._roots[name]
        return roots
