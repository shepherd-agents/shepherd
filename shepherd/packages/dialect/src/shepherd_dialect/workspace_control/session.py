"""Distinct control and execution lifetimes for the workspace facade."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from vcs_core.runtime_api import VcsCore
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver

from shepherd_dialect.workspace_control.drivers import (
    ShepherdRunLedgerDriver,
    ShepherdTaskArtifactDriver,
    ShepherdTaskLedgerDriver,
)
from shepherd_dialect.workspace_control.errors import WorkspaceControlError

if TYPE_CHECKING:
    from pathlib import Path

    from shepherd_dialect.workspace_control.registration_host import RegistrationHost
    from shepherd_dialect.workspace_control.workspace import WorkspaceBackend


@dataclass(frozen=True)
class Inspection:
    """An existing-only view that never activates a carrier."""

    core: VcsCore

    def close(self) -> None:
        self.core.end_control()


class Maintenance(Inspection):
    """Exclusive access to finish an existing operation."""


class Execution(Maintenance):
    """An activated owner also supports new work."""

    def close(self) -> None:
        deactivate = getattr(self.core, "deactivate", None)
        if callable(deactivate):
            deactivate()


class SessionOwner:
    """Own one session and refuse storage access immediately on close."""

    def __init__(self, session: Inspection) -> None:
        self._session = session
        self._closed = False
        self._close_pending = False

    def _live_session(self, operation: str = "access storage") -> VcsCore:
        if self._closed:
            raise WorkspaceControlError(
                f"cannot {operation}: this Shepherd workspace facade is closed. "
                "Open the workspace again with sp.open(...) and reacquire live handles before retrying."
            )
        return self._session.core

    def _require_execution(self, operation: str) -> None:
        self._live_session(operation)
        if not isinstance(self._session, Execution):
            raise WorkspaceControlError(f"cannot {operation} without an active execution session")

    def _require_maintenance(self, operation: str) -> None:
        self._live_session(operation)
        if not isinstance(self._session, Maintenance):
            raise WorkspaceControlError(f"cannot {operation} during read-only inspection")

    @property
    def mg(self) -> VcsCore:
        """Access the live coordinator, including from tasks, runs and flows."""
        return self._live_session()

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Refuse new work immediately. Retry a failed close on the next call."""
        if self._closed and not self._close_pending:
            return
        self._closed = True
        self._close_pending = False
        try:
            self._session.close()
        except BaseException:
            self._close_pending = True
            raise


def execution_core(workspace: Path, backend: WorkspaceBackend | None) -> tuple[VcsCore, RegistrationHost | None]:
    """Load user configuration and carriers only when starting new work."""
    from vcs_core import FilesystemSubstrate, MarkerSubstrate, Store, build_builtin_substrate_context

    from shepherd_dialect.host_bootstrap import check_workspace_schema, workspace_repository
    from shepherd_dialect.run_driver import ShepherdRunDriver
    from shepherd_dialect.workspace_control.registration_host import load_registration_host

    check_workspace_schema(workspace)
    store = Store.open_existing(str(workspace_repository(workspace)))
    config = {} if backend is None else {"backend": backend}
    context = build_builtin_substrate_context(store=store, workspace=workspace, config=config)
    registration_host = load_registration_host(workspace)
    mg = VcsCore(
        str(workspace),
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
        publication_policy=None if registration_host is None else registration_host.publication,
        preparation_bootstrap_policy=None if registration_host is None else registration_host.bootstrap,
    )
    return mg, registration_host


def _recovery_drivers(*, maintenance: bool) -> list[object]:
    return [TaskTraceSubstrateDriver(), ShepherdRunLedgerDriver()] if maintenance else []


def detached_control_core(workspace_id: str, *, maintenance: bool) -> VcsCore:
    """Open only the installation named by its full identifier, regardless of the working directory."""
    from commons_vcs.workspace import validate_workspace_id
    from vcs_core.runtime_api import detached_core

    return detached_core(validate_workspace_id(workspace_id), substrates=_recovery_drivers(maintenance=maintenance))


def control_core(workspace: Path, *, maintenance: bool) -> VcsCore:
    """Select only the drivers needed to complete an interrupted seal."""
    from vcs_core.runtime_api import Store

    from shepherd_dialect.host_bootstrap import check_workspace_schema, workspace_repository

    check_workspace_schema(workspace)
    store = Store.open_existing(str(workspace_repository(workspace)))
    return VcsCore(
        str(workspace), substrates=_recovery_drivers(maintenance=maintenance), store=store, allow_activate_init=False
    )
