"""Lifetimes of existing-only views and single-operation maintenance."""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._host_locks import installation_lock
from vcs_core._installation import open_installation, verify_attachment
from vcs_core._workspace_association import discover_workspace

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core.vcscore import VcsCore


class Access:
    """Control views borrow identity and ground without activating substrate drivers."""

    def __init__(self, owner: VcsCore) -> None:
        self.owner = owner
        self.control = False
        self.maintenance = False
        self.closed = False
        self.commands: frozenset[tuple[str, str]] = frozenset()
        self._stack = ExitStack()

    def require_execution(self) -> None:
        item = self.owner.store._installation
        if item is not None and item.attachment is None:
            raise InvalidRepositoryStateError("A detached workspace cannot execute.")
        if self.control or self.closed:
            raise InvalidRepositoryStateError("A control view cannot become an execution session.")

    def require_write(self) -> None:
        if self.closed or (self.control and not self.maintenance):
            raise InvalidRepositoryStateError("Read-only inspection cannot mutate workspace state.")
        item = self.owner.store._installation
        if item is not None and item.attachment is None and not self.maintenance:
            raise InvalidRepositoryStateError("Detached maintenance requires exclusive ownership.")

    def inspect(self) -> None:
        self._begin(shared=True)

    def maintain(self, commands: frozenset[tuple[str, str]]) -> None:
        self._begin(shared=False)
        self.commands = frozenset(commands)

    def command(self, binding: str, command: str, scope: object) -> None:
        if self.maintenance and scope is self.owner.ground and (binding, command) in self.commands:
            self.require_write()
        else:
            self.require_execution()

    def configure_existing(self, path: Path, bootstrap: object) -> None:
        self.require_write()
        if self.maintenance:
            from pathlib import Path

            root = Path(self.owner.store.repo_path)
            if (
                getattr(bootstrap, "control_root", path) != path
                or path.parent != root
                or path.is_symlink()
                or not path.is_dir()
            ):
                raise InvalidRepositoryStateError("Maintenance requires existing installation registration evidence.")

    def _begin(self, *, shared: bool) -> None:
        if self.closed or self.control or self.owner._ground is not None:
            raise InvalidRepositoryStateError("An active execution cannot become a control view.")
        try:
            item = self.owner.store._installation
            if item is not None:
                self._stack.enter_context(installation_lock(item.root, shared=shared))
                current = open_installation(item.workspace_id)
                if current.root != item.root or current.record != item.record:
                    raise InvalidRepositoryStateError("Workspace changed before control open. Reopen the workspace.")
                if not shared and (current.record.pending_restore or current.record.pending_disposal):
                    raise InvalidRepositoryStateError("Only the original maintenance operation may resume here.")
                if item.attachment is not None:
                    location = discover_workspace(item.attachment.project)
                    if location is None or verify_attachment(current, location).attachment != item.attachment:
                        raise InvalidRepositoryStateError("Workspace changed during control open.")
            if not shared:
                from vcs_core._lock import acquire_session_lock, release_session_lock

                acquire_session_lock(self.owner._repo_path, self.owner._session_id)
                self._stack.callback(release_session_lock, self.owner._repo_path, self.owner._session_id)
            self.owner._ground = self.owner._make_ground_scope()
            self.owner.store._inspection = shared
            self.control = True
            self.maintenance = not shared
        except BaseException:
            self._stack.close()
            raise

    def close(self) -> None:
        if self.control and not self.closed:
            self.owner.store._inspection = True
            self.closed = True
            self.maintenance = False
            self.owner._ground = None
            self._stack.close()
