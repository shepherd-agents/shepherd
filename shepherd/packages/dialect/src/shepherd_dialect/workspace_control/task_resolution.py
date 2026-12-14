"""Record-only selection and dependency resolution for workspace run callers.

The caller captures the task ledger and owns its head, root refusal, launch and
publication. This component reads only the requested task records: non-object
entries are skipped, and ledger-key agreement is not checked here. Whole-ledger
query and retained-admission validation have distinct owners and remain separate.

Prepared records and graph identities are canonical values, not executable or
custody authority. Resolution does not enable linked child execution.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from shepherd_dialect.workspace_control.errors import TaskRegistrationError
from shepherd_dialect.workspace_control.prepared_task_records import PreparedTaskVersion
from shepherd_dialect.workspace_control.schemas import ResolvedTaskGraph, TaskDependencyLock

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control.task_records import TaskDependencySpec


def select_task(payload: Mapping[str, object], task_ref: str) -> PreparedTaskVersion | None:
    """Select an active or explicit version from the captured workspace payload."""
    task_id, requested_version = _split_task_ref(task_ref)
    versions = _task_versions_for_payload(payload, task_id)
    if requested_version is not None:
        return next((version for version in versions if version.version == requested_version), None)
    active = [version for version in versions if version.status == "active"]
    if len(active) > 1:
        raise ValueError(f"task {task_id!r} has multiple active versions")
    return active[0] if active else None


def resolve_task_graph(
    payload: Mapping[str, object],
    root: PreparedTaskVersion,
) -> ResolvedTaskGraph:
    """Resolve exact dependency locks and alias paths; callers validate the root status."""
    dependencies: dict[str, TaskDependencyLock] = {}
    visiting: list[tuple[str, str]] = []

    def visit(task: PreparedTaskVersion, alias_prefix: str | None = None) -> None:
        key = (task.task_id, task.version)
        if key in visiting:
            cycle = " -> ".join(f"{task_id}@{version}" for task_id, version in (*visiting, key))
            raise TaskRegistrationError(f"task dependency cycle detected: {cycle}")
        if task.status == "draft" and task is not root:
            raise TaskRegistrationError(f"task dependency {task.task_id}@{task.version} is draft")
        visiting.append(key)
        try:
            for alias, dependency in task.declared_dependencies.items():
                child = _resolve_dependency_selector(payload, dependency)
                child_alias = alias if alias_prefix is None else f"{alias_prefix}.{alias}"
                dependencies[child_alias] = TaskDependencyLock(
                    alias=child_alias,
                    selector=dependency.selector,
                    lock=child.lock,
                )
                visit(child, child_alias)
        finally:
            visiting.pop()

    visit(root)
    return ResolvedTaskGraph(
        root=root.lock,
        dependencies=dependencies,
    )


def _resolve_dependency_selector(
    payload: Mapping[str, object],
    dependency: TaskDependencySpec,
) -> PreparedTaskVersion:
    versions = _task_versions_for_payload(payload, dependency.task_id)
    if dependency.selector == "active":
        active = [version for version in versions if version.status == "active"]
        if len(active) > 1:
            raise TaskRegistrationError(f"task dependency {dependency.task_id!r} has multiple active versions")
        if not active:
            raise TaskRegistrationError(f"task dependency {dependency.task_id!r} has no active version")
        return active[0]
    if dependency.selector.startswith("v"):
        match = next((version for version in versions if version.version == dependency.selector), None)
        if match is None:
            raise TaskRegistrationError(
                f"task dependency {dependency.task_id!r} has no version {dependency.selector!r}"
            )
        if match.status == "draft":
            raise TaskRegistrationError(f"task dependency {dependency.task_id}@{dependency.selector} is draft")
        return match
    raise TaskRegistrationError(f"unsupported task dependency selector {dependency.selector!r}")


def _task_versions_for_payload(payload: Mapping[str, object], task_id: str) -> tuple[PreparedTaskVersion, ...]:
    tasks = payload.get("tasks", {})
    if not isinstance(tasks, Mapping):
        raise TaskRegistrationError("task ledger payload field 'tasks' must be an object")
    raw_versions = tasks.get(task_id, ())
    if not isinstance(raw_versions, list | tuple):
        raise TaskRegistrationError(f"task ledger versions for {task_id!r} must be a list")
    return tuple(PreparedTaskVersion.from_json(raw) for raw in raw_versions if isinstance(raw, Mapping))


def _split_task_ref(task_ref: str) -> tuple[str, str | None]:
    if not isinstance(task_ref, str) or not task_ref:
        raise ValueError("task_ref must be a non-empty string")
    if "@" not in task_ref:
        return task_ref, None
    task_id, version = task_ref.rsplit("@", 1)
    if not task_id or not version:
        raise ValueError("task_ref must be shaped as task_id@version")
    return task_id, version
