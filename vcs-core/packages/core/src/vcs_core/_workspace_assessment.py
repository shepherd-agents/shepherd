"""Shared installation facts for inert inspection and guarded maintenance."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pygit2

from vcs_core._host_locks import WorkspaceBusyError, installation_lock
from vcs_core._installation import installation_ids, open_installation, verify_attachment
from vcs_core._lock import _holder_is_gone, _read_lock
from vcs_core._materialization_run import read_materialization_run
from vcs_core._recovery_inventory import recovery_inventory_snapshot_for_store
from vcs_core._workspace_association import (
    InstallationError,
    PhysicalIdentity,
    discover_workspace,
    read_locator,
)
from vcs_core._world_storage_installation import default_world_storage_exists, open_existing_default_world_storage
from vcs_core.store import Store

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from vcs_core._installation import ResolvedInstallation


def exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def association_state(item: ResolvedInstallation) -> str:
    """Distinguish lost worktrees from missing volumes and ambiguous locators."""
    record = item.record
    if record.setup_phase != "complete":
        return "retired" if record.setup_phase == "retired" else "incomplete"
    if record.pending_disposal is not None:
        return "disposing"
    if record.pending_restore is not None:
        return "restoring"
    prior = record.active_attachment
    if prior is None:
        return "detached"
    try:
        if PhysicalIdentity.observe(prior.project.parent) != prior.parent_identity:
            return "unknown"
        if not exists(prior.project):
            if prior.project_identity.device != prior.parent_identity.device:
                return "unknown"
            if prior.prefix or exists(prior.git_dir):
                return "unknown"
            return "detached"
        location = discover_workspace(prior.project)
        if location is None:
            return "unknown"
        if read_locator(location) != item.workspace_id:
            # A different, independently verified installation at the former
            # path cannot inherit this history or release its predecessor's claim.
            if PhysicalIdentity.observe(prior.project) == prior.project_identity:
                return "unknown"
            successor = read_locator(location)
            if successor is None or PhysicalIdentity.observe(location.git_dir) == prior.git_identity:
                return "unknown"
            verify_attachment(open_installation(successor), location)
            return "detached"
        verify_attachment(item, location)
    except (OSError, ValueError, RuntimeError):
        return "unknown"
    return "attached"


def active_session(item: ResolvedInstallation) -> bool:
    path = item.store_path / "session.lock"
    return exists(path) and not _holder_is_gone(_read_lock(str(path)))


def recovery_reasons(item: ResolvedInstallation, *, attempt_id: str | None = None) -> list[str]:
    store = Store.open_existing(str(item.store_path))
    snapshot = recovery_inventory_snapshot_for_store(item.store_path, store)
    reasons = []
    for entry in snapshot.items:
        if entry.kind == "materialization_run" and attempt_id is not None:
            run = read_materialization_run(store.repo_path)
            if run and run.run_id == attempt_id and run.session_id == item.workspace_id:
                continue
        reasons.append(entry.kind)
    if any(entry.status == "live" for entry in store.require_scope_registry_projection().entries):
        reasons.append("live scope")
    if exists(item.store_path / "lifecycle-run.json"):
        reasons.append("lifecycle-run.json")
    if exists(item.store_path / "session.json"):
        from vcs_core._ipc import read_session_info, session_owner_gone

        info = read_session_info(str(item.store_path))
        # A crash can leave IPC discovery behind after the session is gone.
        # Do not remove it during inspection. Independent worker and recovery
        # obligations remain blockers, as do malformed or uncertain owners.
        if info is None or not session_owner_gone(info):
            reasons.append("session.json")
    return reasons


def require_idle(item: ResolvedInstallation, *, attempt_id: str | None = None) -> None:
    if item.record.setup_phase != "complete" or item.record.pending_disposal:
        raise InstallationError("Complete setup or disposal before continuing.")
    if active_session(item):
        raise InstallationError("The workspace is active or liveness is uncertain. Close all clients and retry.")
    if reasons := recovery_reasons(item, attempt_id=attempt_id):
        raise InstallationError("Resolve outstanding recovery before maintenance: " + ", ".join(reasons))


def summary(item: ResolvedInstallation) -> dict[str, object]:
    record = item.record
    attachment = record.active_attachment or record.original_attachment
    return {
        "workspace_id": record.workspace_id,
        "path": str(attachment.project),
        "attachment_id": attachment.attachment_id if record.active_attachment else None,
        "state": association_state(item),
        "adoption": record.adoption or "none",
        "setup_phase": record.setup_phase,
        "attempt_id": (record.pending_restore or {}).get("attempt_id"),
    }


def workspace_list() -> Iterator[dict[str, object]]:
    for identifier in installation_ids():
        try:
            item = open_installation(identifier)
            with installation_lock(item.root, shared=True):
                result = summary(open_installation(identifier))
        except (RuntimeError, ValueError, OSError) as exc:
            result = {"workspace_id": identifier, "state": "unknown", "diagnostic": str(exc)}
        yield result


def _sizes(item: ResolvedInstallation) -> dict[str, int | None]:
    import os

    from vcs_core._carrier_storage import verified_scratch

    root = item.store_path
    sizes = {"history": 0, "prepared-runtime": 0, "renders": 0, "carrier": 0}

    def visit(path: Path, *, carrier: bool = False) -> None:
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                child = path / entry.name
                if entry.is_dir(follow_symlinks=False):
                    visit(child, carrier=carrier)
                elif entry.is_file(follow_symlinks=False):
                    if carrier:
                        sizes["carrier"] += entry.stat(follow_symlinks=False).st_size
                        continue
                    parts = child.relative_to(root).parts
                    group = "history"
                    if parts[0] == "prepared-runtime":
                        group = "prepared-runtime"
                    elif parts[:2] == ("runtime", "snapshots"):
                        group = "renders"
                    sizes[group] += entry.stat(follow_symlinks=False).st_size

    visit(root)
    try:
        for scratch in verified_scratch(item):
            visit(scratch, carrier=True)
    except (OSError, RuntimeError, ValueError):
        return {**sizes, "carrier": None}
    return dict(sizes)


def _refs(repo: pygit2.Repository, *, disposal: bool) -> dict[str, str]:
    result: dict[str, str] = {}
    for name in repo.references:
        if name.startswith("refs/vcscore/readers/"):
            if disposal:
                raise InstallationError("Close retained readers before deleting a workspace.")
            continue
        value = repo.references[name].resolve().target
        if not isinstance(value, pygit2.Oid) or not repo.odb.exists(value):
            raise InstallationError(f"Cannot verify workspace history at {name!r}.")
        result[name] = str(value)
    return result


def history_heads(item: ResolvedInstallation, *, disposal: bool = False) -> dict[str, dict[str, str]]:
    """Cover unselected runs, retention, tasks, registration and both completion cursors."""
    repo = pygit2.Repository(str(item.store_path))
    heads = {"coordination": _refs(repo, disposal=disposal)}
    if default_world_storage_exists(item.store_path):
        worlds = open_existing_default_world_storage(item.store_path)
        heads["world"] = _refs(worlds.world_store.repo, disposal=disposal)
        for identifier, store in worlds.stores.items():
            heads[identifier] = _refs(store.repo, disposal=disposal)
    elif item.record.adoption:
        raise InstallationError("Missing selected world history, preserve the workspace.")
    return heads


def _selection(identifier: str, *, detached: bool) -> dict[str, object]:
    from vcs_core._project_storage import detached_core
    from vcs_core._workspace_materialization import plan_workspace_input

    core = detached_core(identifier, substrates=[])
    core.begin_inspection()
    try:
        selection = core._selected_workspace_tree()
        if selection is None:
            raise InstallationError("Missing selected history.")
        frozen = plan_workspace_input(core.store, selection)
        result: dict[str, object] = {
            "selected_head": selection.head,
            "selected_tree": selection.tree_oid,
            "unpushed_files": [change.path for change in frozen.changes()],
        }
        if detached:
            from vcs_core._effect_coverage import verify_file_coverage
            from vcs_core._restore_protocol import check_restore_history

            try:
                check_restore_history(core)
                verify_file_coverage(frozen, files_only=True)
            except (RuntimeError, ValueError, KeyError) as exc:
                result["restore_blocker"] = str(exc)
        return result
    finally:
        core.end_control()


def workspace_info(
    workspace_id: str, *, history: Callable[[str], dict[str, object]] | None = None
) -> dict[str, object]:
    """Report what can be verified without claiming an attachment or a session."""
    from vcs_core._workspace_materialization import read_checkpoint

    item = open_installation(workspace_id)
    with installation_lock(item.root, shared=True):
        item = open_installation(workspace_id)
        result = summary(item)
        result["store_path"] = str(item.store_path)
        if item.record.setup_phase == "complete" and item.record.pending_disposal is None:
            store = Store.open_existing(str(item.store_path))
            # New sessions cannot open under the shared installation lock.
            # An already active owner can publish, so verify its revisions too.
            active = active_session(item)
            before = history_heads(item) if active else None
            result.update(
                active=active,
                recovery=recovery_reasons(item),
                sizes=_sizes(item),
                checkpoint=read_checkpoint(store._repo)[0],
                pending_commits=store.status().commits_ahead,
            )
            if result["state"] == "attached" and (attachment := item.record.active_attachment) is not None:
                from vcs_core._workspace_external import ExternalWorkspace

                result["index_blockers"] = [
                    {"path": entry.path, "reason": entry.reason}
                    for entry in ExternalWorkspace(attachment.project).git_index_blockers()
                ]
            if item.record.adoption and not item.record.pending_restore:
                try:
                    result.update(_selection(workspace_id, detached=result["state"] == "detached"))
                except (RuntimeError, OSError, ValueError, KeyError) as exc:
                    result.update(unpushed_files=None, selection_diagnostic=str(exc))
            if item.record.pending_restore:
                from vcs_core._restore_protocol import inspect_restore

                result["restore"] = inspect_restore(item)
            if history:
                try:
                    result.update(history(workspace_id))
                except (ValueError, RuntimeError, OSError, KeyError) as exc:
                    result.update(runs=None, pending_runs=None, diagnostic=str(exc))
            if active and (not active_session(item) or history_heads(item) != before):
                raise WorkspaceBusyError("Workspace changed during inspection. Retry workspace info.")
        return result
