"""Frozen Shepherd 0.3 task/run/output compatibility evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shepherd_dialect.workspace_control.schemas import RunRecord, TaskDefinitionVersion

_FIXTURE = Path(__file__).with_name("fixtures") / "task_contract_v03_workspace.json"


def _payload() -> dict[str, object]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def test_v03_fixture_preserves_transitive_tasks_retained_run_and_unconsumed_output() -> None:
    payload = _payload()
    assert payload["fixture_schema"] == "shepherd.v03_workspace_compatibility.v1"
    expected = payload["expected"]
    assert isinstance(expected, dict)

    task_ledger = payload["task_ledger"]
    assert isinstance(task_ledger, dict)
    assert task_ledger["schema"] == "shepherd.workspace_control.tasks.v2"
    tasks = task_ledger["tasks"]
    assert isinstance(tasks, dict)
    versions = [raw_versions[0] for raw_versions in tasks.values() if isinstance(raw_versions, list)]
    assert len(versions) == expected["task_count"] == 3
    assert all(isinstance(version, dict) and version["status"] == "active" for version in versions)

    raw_run = payload["run_record"]
    assert isinstance(raw_run, dict)
    assert raw_run["status"] == expected["run_status"] == "retained"
    raw_graph = raw_run["resolved_task_graph"]
    assert isinstance(raw_graph, dict)
    dependencies = raw_graph["dependencies"]
    assert isinstance(dependencies, dict)
    assert sorted(dependencies) == expected["resolved_dependency_aliases"]

    outputs = payload["run_outputs"]
    assert isinstance(outputs, list)
    assert len(outputs) == 1
    assert outputs[0]["state"] == expected["output_state"] == "unconsumed"
    assert outputs[0]["changed_paths"] == ["candidate.txt"]


def test_v03_readers_refuse_ambiguous_identity_with_actionable_upgrade_guidance() -> None:
    payload = _payload()
    task_ledger = payload["task_ledger"]
    assert isinstance(task_ledger, dict)
    tasks = task_ledger["tasks"]
    assert isinstance(tasks, dict)
    raw_task_versions = next(iter(tasks.values()))
    assert isinstance(raw_task_versions, list)
    with pytest.raises(ValueError, match=r"Shepherd 0\.3 identity; re-register"):
        TaskDefinitionVersion.from_json(raw_task_versions[0])

    raw_run = payload["run_record"]
    assert isinstance(raw_run, dict)
    with pytest.raises(ValueError, match=r"Shepherd 0\.3 identity; settle or export"):
        RunRecord.from_json(raw_run)

    expected = _payload()["expected"]
    assert isinstance(expected, dict)
    assert expected["upgrade_disposition"] == "settle-or-export-before-upgrade; re-register-tasks-after-upgrade"
