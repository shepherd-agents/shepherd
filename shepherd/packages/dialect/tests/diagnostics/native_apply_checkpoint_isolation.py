"""Explicit native qualification for the apply fixture's two-copy isolation boundary.

Run this file by name; its filename keeps it outside ordinary test discovery.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

_EXAMPLES = Path(__file__).resolve().parents[5] / "examples" / "workspace-handles"
if str(_EXAMPLES) not in sys.path:
    sys.path.insert(0, str(_EXAMPLES))

from _support import open_workspace, seed_selected_workspace
from support.apply_checkpoint import copy_closed_workspace
from vcs_core.testing import read_world_workspace_file

from shepherd_dialect.workspace_control import RunStartError

TASK_ID = "tests.apply_checkpoint_isolation.write_path"
SOURCE = """
from shepherd_runtime.nucleus import GitRepo


def write_path(repo: GitRepo, path: str, text: str) -> dict[str, str]:
    repo.write(path, text.encode())
    return {"path": path}
"""


@pytest.mark.prepared_native
@pytest.mark.workspace_native_jail
def test_copies_keep_current_basis_records_and_authority_independent(tmp_path: Path) -> None:
    """A's denial and settlement must survive B's separate settlement and reopening."""
    template, a_root, b_root = (tmp_path / name for name in ("template", "a", "b"))
    with open_workspace(template) as workspace:
        workspace.tasks.register_source(
            task_id=TASK_ID,
            module="tests_apply_checkpoint_isolation_tasks",
            source_text=SOURCE,
            entrypoint="write_path",
            may_default="ReadWrite",
        )
        seed_selected_workspace(workspace)
        initial_basis = workspace.git_repo().basis.world_oid
        template_task = workspace.tasks.get(TASK_ID)
        assert template_task is not None
        expected_identity = (template_task.version, template_task.task_revision_digest)

    try:
        copy_closed_workspace(template, a_root)
        copy_closed_workspace(template, b_root)
        shutil.rmtree(template)

        with open_workspace(a_root) as a:
            assert a.git_repo().basis.world_oid == initial_basis
            selected = a.tasks.get(TASK_ID)
            assert selected is not None
            assert (selected.version, selected.task_revision_digest) == expected_identity
            with pytest.raises(RunStartError, match=r"PermissionError|Operation not permitted|Read-only file system"):
                a.run(
                    TASK_ID,
                    repo=a.git_repo(),
                    args={"path": "denied.txt", "text": "NO"},
                    may="ReadOnly",
                    placement="jail",
                )
            denied = a.runs.show("@latest")
            assert denied is not None
            assert denied.status == "failed"
            assert denied.enforcement == "jail"
            assert denied.execution_evidence.requested_placement == "jail"
            assert denied.execution_evidence.resolved_placement == "jail"
            assert denied.execution_evidence.enforcement_basis == "launch_confined_attempted"
            assert denied.task_executions[0].status == "failed"
            assert denied.task_executions[0].error is not None
            assert "PermissionError" in denied.task_executions[0].error["message"]
            assert read_world_workspace_file(a.mg._world_storage(), a.git_repo().basis.world_oid, "denied.txt") is None

            a_run = a.run(TASK_ID, repo=a.git_repo(), args={"path": "a.txt", "text": "A"}, placement="jail")
            a_result = a.select(a_run.output())
            a_head = a_result.parent_world_after
            assert a.git_repo().basis.world_oid == a_head
            assert read_world_workspace_file(a.mg._world_storage(), a_head, "a.txt") == b"A"

        with open_workspace(b_root) as b:
            assert b.git_repo().basis.world_oid == initial_basis
            selected = b.tasks.get(TASK_ID)
            assert selected is not None
            assert (selected.version, selected.task_revision_digest) == expected_identity
            b_run = b.run(TASK_ID, repo=b.git_repo(), args={"path": "b.txt", "text": "B"}, placement="jail")
            b_result = b.select(b_run.output())
            b_head = b_result.parent_world_after
            assert b.git_repo().basis.world_oid == b_head

        with open_workspace(a_root) as a:
            assert a.git_repo().basis.world_oid == a_head
            assert read_world_workspace_file(a.mg._world_storage(), a_head, "a.txt") == b"A"
            assert read_world_workspace_file(a.mg._world_storage(), a_head, "b.txt") is None
            assert {row.run_ref for row in a.runs.list()} == {denied.run_ref, a_run.run_ref}
            assert {output.owner.run_id for output in a.runs.outputs()} == {a_run.run_ref}
            assert a.runs.outputs(run_ref=a_run.run_ref)[0].state == "selected"
            assert a.runs.show(b_run.run_ref) is None

        with open_workspace(b_root) as b:
            assert b.git_repo().basis.world_oid == b_head
            assert read_world_workspace_file(b.mg._world_storage(), b_head, "b.txt") == b"B"
            assert read_world_workspace_file(b.mg._world_storage(), b_head, "a.txt") is None
            assert {row.run_ref for row in b.runs.list()} == {b_run.run_ref}
            assert {output.owner.run_id for output in b.runs.outputs()} == {b_run.run_ref}
            assert b.runs.outputs(run_ref=b_run.run_ref)[0].state == "selected"
            assert b.runs.show(a_run.run_ref) is None
    finally:
        for root in (template, a_root, b_root):
            shutil.rmtree(root, ignore_errors=True)
