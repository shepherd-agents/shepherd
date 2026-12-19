"""Explicit authority-decision coverage for the retained-output application SPI.

The public apply facade owns disjoint, overlap and degenerate settlement, including resulting world
bytes and consume-once checks. These cases keep the distinct explicit ``decide=`` authority path.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_EXAMPLES = Path(__file__).resolve().parents[4] / "examples" / "workspace-handles"
if str(_EXAMPLES) not in sys.path:
    sys.path.insert(0, str(_EXAMPLES))

from _support import copy_git_repo, demo_workspace, seed_selected_workspace

from shepherd_dialect.workspace_control.workspace import (
    _validated_retained_run_output_settlement_request,
)

pytestmark = [pytest.mark.prepared_native, pytest.mark.workspace_native_jail]


# A path-parameterized candidate task: parallel candidates that write DIFFERENT files are disjoint,
# unlike the examples' fixed-`candidate.txt` propose task.
_PATH_TASK_ID = "tests.apply_e2e.write_path"
_PATH_TASK_SOURCE = """
from shepherd_runtime.nucleus import GitRepo


def write_path(repo: GitRepo, path: str, text: str) -> dict[str, str]:
    repo.write(path, text.encode())
    return {"path": path}
"""


def _register_path_task(workspace) -> None:
    workspace.tasks.register_source(
        task_id=_PATH_TASK_ID,
        module="tests_apply_e2e_tasks",
        source_text=_PATH_TASK_SOURCE,
        entrypoint="write_path",
        may_default="ReadWrite",
    )


def _application_plan_descriptor() -> dict[str, object]:
    return {
        "schema": "shepherd.permission-plan.v1",
        "fallback": "refuse",
        "assignments": [
            {
                "monitor": "carrier_check_at_commit",
                "timing": "commit",
                "completeness_basis": "exact_tree_diff",
                "tamper_basis": "content_addressed_store",
                "route": "retained_output_application",
                "evidence": {
                    "effective_match_digest": "m" * 8,
                    "authority_surface_plan_digest": "p" * 8,
                },
            }
        ],
    }


def _apply_with_authority(ws, output, decide):
    from vcs_core._permission_plan_evidence import permission_plan_digest

    descriptor = _application_plan_descriptor()
    request = _validated_retained_run_output_settlement_request(ws, output)
    return ws.mg.apply_retained_output(
        request.handle,
        parent=request.parent,
        binding=request.binding,
        decide=decide,
        effective_match_digest="m" * 8,
        authority_surface_plan_digest="p" * 8,
        permission_plan_digest=permission_plan_digest(descriptor),
        permission_plan_descriptor=descriptor,
    )


def test_authority_denied_apply_publishes_no_world_and_writes_no_receipt() -> None:
    """T1 W2.4(xiv): a denied decision fails the apply closed BEFORE publication."""
    with demo_workspace(None, keep=False) as ws:
        _register_path_task(ws)
        repo = seed_selected_workspace(ws)
        task = ws.tasks.task(_PATH_TASK_ID)

        run_a = task.run(repo=copy_git_repo(repo), args={"path": "a.txt", "text": "A"}, placement="jail")
        run_b = task.run(repo=copy_git_repo(repo), args={"path": "b.txt", "text": "B"}, placement="jail")
        out_b = run_b.output()
        ws.select(run_a.output())
        world_before = ws.git_repo().basis.world_oid

        with pytest.raises(Exception, match="application denied by authority"):
            _apply_with_authority(ws, out_b.refresh(), decide=lambda request: "denied")

        assert ws.git_repo().basis.world_oid == world_before  # no world published
        assert out_b.refresh().state == "unconsumed"  # no receipt written; output still settleable

        # The output remains genuinely settleable after the denial (fail-closed, not consumed).
        result = _apply_with_authority(ws, out_b.refresh(), decide=lambda request: "allowed")
        assert result.settlement.action == "applied"


def test_authority_allowed_apply_records_application_evidence() -> None:
    """T1 W2.4(xiv): an allowed decision records D7 authority evidence on receipt + result."""
    with demo_workspace(None, keep=False) as ws:
        _register_path_task(ws)
        repo = seed_selected_workspace(ws)
        task = ws.tasks.task(_PATH_TASK_ID)

        run_a = task.run(repo=copy_git_repo(repo), args={"path": "a.txt", "text": "A"}, placement="jail")
        run_b = task.run(repo=copy_git_repo(repo), args={"path": "b.txt", "text": "B"}, placement="jail")
        out_b = run_b.output()
        ws.select(run_a.output())

        result = _apply_with_authority(ws, out_b.refresh(), decide=lambda request: "allowed")
        assert result.settlement.action == "applied"
        assert result.authority_outcome == "allowed"
        assert result.authority_operation_id
        assert result.authority_settlement_operation_id
        assert result.settlement.authority_operation_id == result.authority_operation_id
        assert result.settlement.authority_outcome == "allowed"
        assert out_b.refresh().state == "applied"
