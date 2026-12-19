"""Check actual grant derivation, guest boundaries and execution after reopening."""

from __future__ import annotations

import os

import pytest
from vcs_core.testing import local_preparation_available

from shepherd_dialect.host_bootstrap import initialize_workspace
from shepherd_dialect.workspace_control import ShepherdWorkspace

_SOURCE = """
from __future__ import annotations
from dataclasses import replace
import importlib.util
import sys
from shepherd import May, ReadOnly, ReadWrite, TaskRepo

first = May[TaskRepo, replace(ReadOnly)]
type Text = str

def inspect_data(repo: May[TaskRepo, ReadOnly]) -> str:
    assert repo.authority == {'read'}
    try:
        repo.write('forbidden.txt', b'escape')
    except PermissionError:
        return repo.read('docs/brief.txt').decode()
    raise AssertionError('read-only grant widened')

def publish(docs: May[TaskRepo, ReadOnly], backend: May[TaskRepo, ReadWrite], suffix: Text = '!') -> None:
    assert docs.authority == {'read'}
    assert backend.authority == {'read', 'write'}
    assert sys.version_info[:3] == (3, 12, 13)
    for name in ('click', 'cffi', 'typing_extensions', 'pydantic', 'pygit2', 'vcs_core'):
        assert importlib.util.find_spec(name) is None
    backend.write('result.txt', docs.read('brief.txt') + suffix.encode())
"""


@pytest.mark.prepared_native
def test_guest_preserves_mixed_grants_after_reopen(tmp_path):
    if not local_preparation_available():
        if os.environ.get("PREPARATION_REQUIRE_NATIVE") == "1":
            pytest.fail("requires a qualified native runtime")
        pytest.skip("requires a qualified native runtime")
    for name in ("docs", "backend"):
        (tmp_path / name).mkdir()
    (tmp_path / "docs/brief.txt").write_text("Review")
    (tmp_path / "backend/base.txt").write_text("original")
    initialize_workspace(tmp_path, adopt="worktree")
    with ShepherdWorkspace.discover(tmp_path, backend="copy") as ws:
        for name in ("inspect_data", "publish"):
            ws.tasks.register_source(task_id=name, module="guest_tasks", entrypoint=name, source_text=_SOURCE)
    with ShepherdWorkspace.discover(tmp_path, backend="copy") as ws:
        task = ws.tasks.get("inspect_data@v1")
        assert task.contract.to_json()["intrinsic_policy"] == {"may_default": "ReadOnly"}
        assert task.contract.to_json()["parameters"][0]["grant"]["clauses"][0]["mutates"] is False
        readonly = ws.run("inspect_data@v1", repo=ws.git_repo(), placement="jail")
        assert readonly.record.enforcement == "jail"
        assert readonly.output().changed_paths == ()
        readonly.output().discard()
        handles = {name: ws.bind(root=name, name=name) for name in ("docs", "backend")}
        out = ws.run("publish@v1", bindings=handles, placement="jail")
        assert out.record.enforcement == "jail"
        assert out.output().changed_paths == ("backend/result.txt",)
        assert out.output().read_text("backend/result.txt") == "Review!"
        out.output().discard()
    assert not (tmp_path / "forbidden.txt").exists()
    assert not (tmp_path / "backend/result.txt").exists()


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        (b"ModuleNotFoundError: private input", "import error"),
        (b"SyntaxError: private input\n", "syntax error"),
        (b"other: private input", "clean zero exit"),
    ],
)
def test_registration_diagnostic_never_replays_worker_text(diagnostic, expected):
    from shepherd_dialect.workspace_control.preparation_attempts import _refusal_hint

    assert expected in _refusal_hint(diagnostic)
    assert "private input" not in _refusal_hint(diagnostic)
