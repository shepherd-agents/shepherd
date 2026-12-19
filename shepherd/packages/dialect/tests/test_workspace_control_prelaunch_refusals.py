"""Public prelaunch refusals with real owners/stores and a controlled declaration worker.

The native kwargs success and prepared Body capstones retain real declaration/jail coverage. These
cases observe public validation order and durable outcome, which do not require launching a child.
"""

from __future__ import annotations

import pytest
from test_prepared_public_lifecycle import SYNTHETIC_PLATFORM, _readonly_repository_contract, _workspace
from vcs_core.spi import ExecutionCapability

from shepherd_dialect.workspace_control import RunStartError, WorkspaceControlError

_WRITER = """
from shepherd import GitRepo

def work(repo: GitRepo, payload: int = 1) -> None:
    raise AssertionError("prelaunch refusal must not launch the Body")
"""
_SHADOW = """
from shepherd import GitRepo

def work(target: GitRepo, bindings: str) -> None:
    raise AssertionError("prelaunch refusal must not launch the Body")
"""


def _registered_workspace(tmp_path, monkeypatch, source=_WRITER):
    # The real registration owner publishes this controlled worker result. Native declaration
    # capstones keep source lowering coverage; these tests own the later public validation order.
    contract = _readonly_repository_contract()
    handle = contract["parameters"][0]
    handle["annotation"]["metadata"][0]["profile"] = "readwrite"
    handle["grant"]["clauses"][0]["mutates"] = True
    contract["intrinsic_policy"]["may_default"] = "ReadWrite"
    if source == _SHADOW:
        handle["name"] = "target"
        handle["grant"]["grant_ref"] = "signature:target"
    contract["parameters"].append(
        {
            "name": "bindings" if source == _SHADOW else "payload",
            "kind": "positional_or_keyword",
            "annotation": {
                "schema": "shepherd.type_node.v3",
                "kind": "name",
                "symbol": "builtins.str" if source == _SHADOW else "builtins.int",
            },
            "has_default": False,
        }
    )
    workspace = _workspace(tmp_path, monkeypatch, contract)
    monkeypatch.setattr("shepherd_dialect.workspace_control.workspace.native_jail_available", lambda: True)
    monkeypatch.setattr(
        "shepherd_dialect.workspace_control.prepared_execution.runtime_platform", lambda: SYNTHETIC_PLATFORM
    )

    def refuse_launch(*_args, **_kwargs):
        pytest.fail("a prelaunch refusal reached confined launch")

    monkeypatch.setattr(ExecutionCapability, "launch_confined", refuse_launch)
    workspace.tasks.register_source(task_id="prelaunch", module="prelaunch", entrypoint="work", source_text=source)
    return workspace


def test_public_bindings_shadow_refuses_before_target_validation(tmp_path, monkeypatch):
    workspace = _registered_workspace(tmp_path, monkeypatch, _SHADOW)
    try:
        before = workspace.mg.world_oid()
        with pytest.raises(WorkspaceControlError, match=r"shadow reserved run option.*args=\{"):
            workspace.run("prelaunch", repo=workspace.git_repo(), bindings="value")
        assert workspace.mg.world_oid() == before
        assert workspace.runs.list() == ()
    finally:
        workspace.close()


def test_public_bindings_type_refuses_before_publication(tmp_path, monkeypatch):
    workspace = _registered_workspace(tmp_path, monkeypatch)
    try:
        before = workspace.mg.world_oid()
        with pytest.raises(WorkspaceControlError, match="bindings= must be a non-empty mapping"):
            workspace.run("prelaunch", bindings="not-a-mapping", payload=1)
        assert workspace.mg.world_oid() == before
        assert workspace.runs.list() == ()
    finally:
        workspace.close()


def test_public_prepared_body_advisory_refuses_before_publication(tmp_path, monkeypatch):
    workspace = _registered_workspace(tmp_path, monkeypatch)
    try:
        before = workspace.mg.world_oid()
        with pytest.raises(RunStartError, match="prepared Body requires placement='auto' or placement='jail'"):
            workspace.run("prelaunch", repo=workspace.git_repo(), placement="advisory")
        assert workspace.mg.world_oid() == before
        assert workspace.runs.list() == ()
    finally:
        workspace.close()


def test_public_prelaunch_serialization_failure_records_advisory_outcome(tmp_path, monkeypatch):
    workspace = _registered_workspace(tmp_path, monkeypatch)
    try:
        with pytest.raises(RunStartError, match="unsupported task value; no object or handle reconstruction"):
            workspace.run("prelaunch", repo=workspace.git_repo(), args={"payload": object()}, placement="jail")
        record = workspace.runs.show("@latest")
        assert record is not None
        assert record.status == "failed"
        assert record.enforcement == "advisory"
        assert record.execution_evidence.requested_placement == "jail"
        assert record.execution_evidence.resolved_placement == "jail"
        assert record.execution_evidence.enforcement_basis == "prelaunch_advisory"
        assert record.task_executions[0].executor_kind == "confined_process"
        assert record.task_executions[0].metadata["placement"] == "jail"
        assert record.task_executions[0].metadata["launch_confined_attempted"] is False
        assert workspace.mg.list_orphaned_operations() == ()
    finally:
        workspace.close()
