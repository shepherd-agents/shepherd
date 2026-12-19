from __future__ import annotations

import json

import pytest

from shepherd_dialect.workspace_control.identities import (
    RunRef,
    TaskRef,
    WorkspaceRef,
    coerce_exact_run_ref,
    coerce_optional_run_ref,
    coerce_optional_run_selector,
    coerce_run_ref,
    coerce_run_selector,
    coerce_task_ref,
    coerce_workspace_ref,
)


def test_task_ref_is_pure_value_identity_with_payload_roundtrip() -> None:
    ref = TaskRef("sample_tasks.fix_bug@v2")

    payload = json.loads(json.dumps(ref.to_payload()))

    assert str(ref) == "sample_tasks.fix_bug@v2"
    assert TaskRef.from_payload(payload) == ref
    assert coerce_task_ref(ref) == "sample_tasks.fix_bug@v2"
    assert coerce_task_ref("sample_tasks.fix_bug") == "sample_tasks.fix_bug"


@pytest.mark.parametrize("value", ["", "task@", "@v1", "task ref"])
def test_task_ref_rejects_empty_or_malformed_values(value: str) -> None:
    with pytest.raises(ValueError):
        TaskRef(value)


def test_workspace_ref_is_pure_value_identity_with_payload_roundtrip(tmp_path) -> None:
    identifier = "ws-" + "a" * 32
    ref = WorkspaceRef(identifier)

    payload = json.loads(json.dumps(ref.to_payload()))

    assert str(ref) == identifier
    assert payload == {"schema": "shepherd.workspace_control.workspace_ref.v2", "id": identifier}
    assert WorkspaceRef.from_payload(payload) == ref
    assert coerce_workspace_ref(ref) == coerce_workspace_ref(identifier) == identifier
    assert not hasattr(WorkspaceRef, "from_path")
    with pytest.raises(ValueError, match="schema"):
        WorkspaceRef.from_payload({"schema": "shepherd.workspace_control.workspace_ref.v1", "id": str(tmp_path)})
    with pytest.raises(ValueError, match="exactly"):
        WorkspaceRef.from_payload({**payload, "path": str(tmp_path)})
    for bad in (str(tmp_path), "@latest", identifier[:-1], identifier + "b", identifier.upper(), "workspace-main"):
        with pytest.raises(ValueError):
            coerce_workspace_ref(bad)
        with pytest.raises(ValueError):
            WorkspaceRef.from_payload({**payload, "id": bad})
    with pytest.raises(TypeError):
        coerce_workspace_ref(tmp_path)


def test_run_ref_reuses_runtime_identity_with_payload_roundtrip() -> None:
    ref = RunRef(id="run-123")

    payload = json.loads(json.dumps(ref.to_payload()))

    assert str(ref) == "run-123"
    assert RunRef.from_payload(payload) == ref
    assert coerce_run_ref(ref) == "run-123"
    assert coerce_run_ref("run-123") == "run-123"
    assert coerce_exact_run_ref(ref) == "run-123"
    assert coerce_optional_run_ref(None) is None
    assert coerce_run_selector(ref) == "run-123"
    assert coerce_run_selector("@latest") == "@latest"
    assert coerce_optional_run_selector(None) is None


def test_identity_payloads_fail_closed_for_wrong_schema_or_empty_id() -> None:
    with pytest.raises(ValueError, match="schema"):
        TaskRef.from_payload({"schema": "wrong", "id": "task"})
    with pytest.raises(ValueError, match="non-empty"):
        WorkspaceRef.from_payload({"schema": "shepherd.workspace_control.workspace_ref.v2", "id": ""})
    with pytest.raises(ValueError, match="non-empty"):
        RunRef(id="")
    with pytest.raises(ValueError, match="exact run id"):
        RunRef(id="@latest")
    with pytest.raises(ValueError, match="exact run id"):
        coerce_run_ref("@latest")


def test_run_index_uses_exact_identity_and_never_expands_prefix(tmp_path) -> None:
    import shepherd as sp

    from shepherd_dialect.host_bootstrap import initialize_workspace

    initialize_workspace(tmp_path, adopt="worktree")
    with sp.open(tmp_path, backend="copy") as ws:
        for missing in ("not-a-run", RunRef("not-a-run")):
            with pytest.raises(KeyError):
                ws.runs[missing]
        for invalid in ("", "@latest"):
            with pytest.raises(ValueError):
                ws.runs[invalid]
        with pytest.raises(TypeError):
            ws.runs[object()]
        first = ws.edit("a", "one")
        assert ws.runs.show(first.run_ref[:-1]) == first.record
        with pytest.raises(KeyError):
            ws.runs[first.run_ref[:-1]]
        with pytest.raises(KeyError):
            ws.runs[RunRef(first.run_ref[:-1])]
        second = ws.edit("b", "two")
        assert ws.runs.show("@latest") == second.record
        with pytest.raises(ValueError, match="ambiguous"):
            ws.runs.show("run-")
        with pytest.raises(KeyError):
            ws.runs["run-"]
        assert ws.runs[first.run_ref].record == ws.runs[first.ref].record == first.record
        assert ws.runs[first.ref].read_text("a") == "one"
        first.discard()
        second.discard()
