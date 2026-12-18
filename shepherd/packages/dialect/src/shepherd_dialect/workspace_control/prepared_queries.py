"""Coherent selected queries for the prepared task-ledger epoch."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shepherd_dialect.workspace_control._prepared_json import array, record
from shepherd_dialect.workspace_control.ledger_contracts import TASK_LEDGER_BINDING
from shepherd_dialect.workspace_control.prepared_retention import validate_retained_ledger
from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskVersion

if TYPE_CHECKING:
    from vcs_core.runtime_api import VcsCore


def list_prepared_tasks(
    core: VcsCore, *, status: str | None = None, prefix: str | None = None
) -> tuple[PreparedTaskVersion, ...]:
    """Read the selected prepared versions without publishing transient reader refs."""
    with core.read_binding_snapshot((TASK_LEDGER_BINDING,), retain=False) as snapshot:
        selected = snapshot.read_selected(TASK_LEDGER_BINDING)
        if selected is None:
            return ()
        ledger = validate_retained_ledger(selected.payload)
    return tuple(
        PreparedTaskVersion.from_json(item)
        for task_id, items in record(ledger["tasks"]).items()
        for item in array(items)
        if (prefix is None or task_id.startswith(prefix)) and (status is None or record(item)["status"] == status)
    )


def get_prepared_task(core: VcsCore, task_ref: str) -> PreparedTaskVersion | None:
    """Resolve an exact version or the sole active version from the selected ledger."""
    task_id, separator, version = task_ref.rpartition("@")
    if not separator:
        task_id, version = task_ref, ""
    if not task_id or (separator and not version):
        raise ValueError("task reference must be a task id or task_id@version")
    candidates = [item for item in list_prepared_tasks(core) if item.task_id == task_id]
    if version:
        return next((item for item in candidates if item.version == version), None)
    active = [item for item in candidates if item.status == "active"]
    if len(active) > 1:
        raise ValueError(f"task {task_id!r} has multiple active versions")
    return active[0] if active else None


__all__ = ["get_prepared_task", "list_prepared_tasks"]
