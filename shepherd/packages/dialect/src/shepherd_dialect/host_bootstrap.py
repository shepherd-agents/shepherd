"""Host-side workspace bootstrap and capability probes for CLI/quickstart use.

Dialect is the designated vcs-core integration home (`test_d2_boundary`), so the
public ``shepherd`` package and the quickstart templates route their vcs-core
needs through here instead of importing ``vcs_core`` directly. Everything here
uses only the **public** ``vcs_core.runtime_api`` surface — no ``vcs_core._*``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pathlib import Path

WorkspaceAdoptMode = Literal["none", "git-head", "worktree"]


def native_jail_available() -> bool:
    """Whether a native syscall-jail backend is usable on this host."""
    from vcs_core.runtime_api import native_jail_available as _impl

    return _impl(verify_read_guard=True)


@dataclass(frozen=True)
class WorkspaceInitResult:
    """Outcome of :func:`initialize_workspace`: store status and adoption count."""

    status: str  # "created" | "already initialized"
    adopted_count: int
    already_initialized: bool
    workspace_id: str | None = None
    git_created: bool = False
    adoption: str | None = None
    location: Path | None = None


class WorkspaceInitError(RuntimeError):
    """Raised when workspace bootstrap cannot proceed (fail-closed)."""


def workspace_repository(workspace: Path) -> Path:
    """Resolve the private store through core, preserving predictable CLI errors."""
    from vcs_core.runtime_api import repository_path

    try:
        return repository_path(workspace)
    except (RuntimeError, ValueError, OSError) as exc:
        raise WorkspaceInitError(str(exc)) from exc


def workspace_facts(identifier: str) -> dict[str, object]:
    """Return the same installation and checkout assessment used by workspace info."""
    from vcs_core.runtime_api import workspace_info

    return workspace_info(identifier)


def retire_incomplete_setup(identifier: str) -> None:
    """Release a proven incomplete claim and preserve its store for inspection."""
    from vcs_core.runtime_api import retire_setup

    try:
        retire_setup(identifier)
    except (RuntimeError, OSError, ValueError) as exc:
        raise WorkspaceInitError(str(exc)) from exc


def check_workspace_schema(workspace: Path) -> None:
    """Reject unsupported persisted state before initializing Git, stores or a session."""
    from vcs_core.runtime_api import read_installed_ground_binding

    from shepherd_dialect.workspace_control.ledger_contracts import TASK_LEDGER_BINDING
    from shepherd_dialect.workspace_control.prepared_retention import validate_retained_ledger
    from shepherd_dialect.workspace_control.prepared_task_records import LEDGER_SCHEMA

    repository = workspace_repository(workspace)
    try:
        repository.lstat()
    except FileNotFoundError as exc:
        raise WorkspaceInitError(f"{workspace} is not a Shepherd workspace. Run `shepherd init` first.") from exc
    try:
        selected = read_installed_ground_binding(str(repository), TASK_LEDGER_BINDING)
    except (RuntimeError, ValueError, OSError) as exc:
        raise WorkspaceInitError(str(exc)) from exc
    if selected is not None and selected.get("schema") != LEDGER_SCHEMA:
        raise WorkspaceInitError(
            f"unsupported task ledger schema: {selected.get('schema')!r}. "
            "Preserve this store and initialize a fresh directory with only your project files."
        )
    if selected is not None:
        try:
            validate_retained_ledger(selected)
        except (TypeError, ValueError) as exc:
            raise WorkspaceInitError(f"invalid task ledger: {exc}") from exc


def initialize_workspace(
    workspace: Path,
    *,
    adopt: WorkspaceAdoptMode = "none",
    explicit_adopt: bool = False,
    init_git: bool = False,
    require_git: bool = False,
    resume: str | None = None,
    fresh_after: str | None = None,
) -> WorkspaceInitResult:
    """Use the core setup owner for discovery, preflight, adoption and retry."""
    from vcs_core.runtime_api import initialize_project

    try:
        setup = initialize_project(
            workspace,
            adoption=None if adopt == "none" else adopt,
            explicit=explicit_adopt,
            require_git=require_git,
            init_git=init_git,
            resume=resume,
            fresh_after=fresh_after,
        )
        check_workspace_schema(workspace)
    except (RuntimeError, OSError, ValueError) as exc:
        raise WorkspaceInitError(str(exc)) from exc
    return WorkspaceInitResult(
        "created" if setup.created else "already initialized",
        setup.result.effect_count if setup.result else 0,
        not setup.created,
        setup.workspace_id,
        setup.git_created,
        setup.adoption,
        setup.repository,
    )
