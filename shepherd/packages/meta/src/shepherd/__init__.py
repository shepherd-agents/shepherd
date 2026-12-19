"""Public facade for Shepherd — the ``sp`` surface.

``import shepherd as sp`` exposes the whole first-run user API in one place:

* the offline **syntax nucleus** (``task``, ``workspace``, ``handle``, and the
  model/effect/permission algebra), and
* the **substrate-handle surface** (``GitRepo``, ``May``, ``RunOutput``,
  ``Changeset``, settlement, ``Flow``, …).

The handle surface lives in ``shepherd_dialect.workspace_control``. Its symbols
are **lazily** loaded on first attribute access (PEP 562). Declaration nouns such
as ``GitRepo``, ``May`` and ``ReadOnly`` are engine-free; workspace operations
load the ``vcs_core`` substrate engine when requested.

Advanced runtime, provider, context, domain, export, and device APIs remain
available from their owner packages.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from shepherd_runtime.effects import (
    EffectNotPermitted,
    EffectSurfaceEmpty,
    EffectSurfaceTooWide,
    Match,
    OverbroadHandler,
    Plan,
    PlanNotExtractable,
    Subset,
    handle,
)
from shepherd_runtime.nucleus import (
    AmbientWorldAccessRefused,
    AmbiguousTaskBody,
    Artifact,
    DeliveryException,
    DeliveryFailed,
    GitRepo,
    GitRepoBasis,
    Run,
    RunInProgress,
    RunRef,
    Workspace,
    deliver,
    emit_artifact,
    task,
    workspace,
)
from shepherd_runtime.nucleus.profiles import Permissive
from shepherd_runtime.scope import current_binding

from shepherd._effect_facade import ask, tell

if TYPE_CHECKING:
    from pathlib import Path

    from shepherd_dialect.workspace_control import (
        FROM_CHECKOUT,
        AgentSpec,
        Changeset,
        ChangesetStat,
        Flow,
        FlowControlClient,
        GitRepoGrant,
        May,
        ReadOnly,
        ReadWrite,
        RunOutput,
        ShepherdWorkspace,
        TaskRepo,
        WorkspaceRef,
        WorkspaceRun,
        WorkspaceTask,
        agent,
    )

__version__ = "0.4.0"

# The handle surface, resolved lazily (PEP 562). Every name here lives in
# ``shepherd_dialect.workspace_control``. Its own lazy exports keep declaration
# grants engine-free while workspace operations load their execution owners.
# The offline first-run and declaration paths can import without the engine.
_LAZY_MODULE = "shepherd_dialect.workspace_control"
_LAZY: frozenset[str] = frozenset(
    {
        "ShepherdWorkspace",
        "FROM_CHECKOUT",
        "WorkspaceRef",
        "RunOutput",
        "WorkspaceRun",
        "WorkspaceTask",
        "Changeset",
        "ChangesetStat",
        "May",
        "ReadOnly",
        "ReadWrite",
        "GitRepoGrant",
        "agent",
        "AgentSpec",
        "TaskRepo",
        "Flow",
        "FlowControlClient",
    }
)


def open(  # noqa: A001
    cwd: str | Path = ".",
    *,
    activate: bool = True,
    backend: Literal["clonefile", "fuse", "kernel", "copy"] | None = None,
) -> ShepherdWorkspace:
    """Open the exact project directory initialized with ``shepherd init``.

    Use ``with sp.open(path) as ws`` to edit files or run registered tasks.
    Use ``activate=False`` for read-only inspection. Compare ``ws.ref.id``
    with your saved workspace ID before reopening a run via ``ws.runs[run_id]``.
    The checkout may have moved since your previous session. The full ID
    identifies the local history and ``ws.workspace_path`` gives its current path.

    The default backend selects a working carrier for this host. Specify
    ``clonefile``, ``fuse``, ``kernel`` or ``copy`` to require a particular carrier.
    For trusted, process-local ``@task`` functions use ``sp.workspace``.
    """
    from shepherd_dialect.workspace_control import ShepherdWorkspace

    return ShepherdWorkspace.discover(cwd, activate=activate, backend=backend)


def __getattr__(name: str) -> Any:
    """Resolve the lazy handle surface on first access (PEP 562)."""
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(_LAZY_MODULE), name)
    globals()[name] = value  # cache so subsequent access skips __getattr__
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_LAZY})


# Ordered by the teaching flow, not alphabetically.
__all__ = [  # noqa: RUF022
    "__version__",
    # offline syntax nucleus
    "workspace",
    "Workspace",
    "task",
    "deliver",
    "handle",
    "ask",
    "tell",
    "Permissive",
    "current_binding",
    # runs / delivery
    "Run",
    "RunRef",
    "RunInProgress",
    "AmbientWorldAccessRefused",
    "AmbiguousTaskBody",
    "DeliveryException",
    "DeliveryFailed",
    "emit_artifact",
    "Artifact",
    # effect / permission algebra
    "Match",
    "Plan",
    "Subset",
    "EffectNotPermitted",
    "EffectSurfaceEmpty",
    "EffectSurfaceTooWide",
    "OverbroadHandler",
    "PlanNotExtractable",
    # handle surface — GitRepo value noun is eager+light; the rest lazy
    "GitRepo",
    "GitRepoBasis",
    "open",
    "FROM_CHECKOUT",
    "WorkspaceRef",
    "ShepherdWorkspace",
    "WorkspaceRun",
    "WorkspaceTask",
    "RunOutput",
    "Changeset",
    "ChangesetStat",
    "May",
    "ReadOnly",
    "ReadWrite",
    "GitRepoGrant",
    "agent",
    "AgentSpec",
    "TaskRepo",
    "Flow",
    "FlowControlClient",
]
