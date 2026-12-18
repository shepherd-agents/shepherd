"""Unsupported state is rejected before initialization, activation or query side effects."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from shepherd.cli import main
from shepherd_dialect.host_bootstrap import WorkspaceInitError, initialize_workspace
from shepherd_dialect.workspace_control import ShepherdWorkspace, prepared_retention, prepared_task_records
from shepherd_dialect.workspace_control.drivers import mint_ledger_write_authority
from shepherd_dialect.workspace_control.ledger_contracts import TASK_LEDGER_BINDING

import shepherd as sp

if TYPE_CHECKING:
    from pathlib import Path


def _inventory(root: Path) -> dict[str, str]:
    """Include locks, ordinary files, bare-repository refs, stored objects and directories."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        for path in root.rglob("*")
    }


def _select_unknown_task_schema(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with ShepherdWorkspace.discover(root, backend="copy") as workspace, monkeypatch.context() as writer:
        schema = "test/unknown-tasks"
        writer.setattr(prepared_task_records, "LEDGER_SCHEMA", schema)
        writer.setattr(prepared_retention, "validate_retained_ledger", lambda _payload: None)
        workspace.mg.exec(
            TASK_LEDGER_BINDING,
            "publish",
            scope=workspace.mg.ground,
            payload={"schema": schema, "tasks": {}},
            authority=mint_ledger_write_authority(),
        )


@pytest.mark.parametrize("schema", ["world storage installation", "task ledger"])
def test_unknown_schema_preserves_store_and_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schema: str
) -> None:
    """Unknown epochs refuse equally on mutating, activation and inert query entry points."""
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setenv("SHEPHERD_INTERPRETER_LAYERS", str(tmp_path / "missing"))
    (root / "keep.txt").write_text("keep\n")
    setup = initialize_workspace(root, adopt="worktree", require_git=True, init_git=True)
    assert setup.location
    if schema == "task ledger":
        _select_unknown_task_schema(root, monkeypatch)
    else:
        path = setup.location / "world-vectors/world-stores.json"
        config = json.loads(path.read_bytes())
        config["schema"] = "test/unknown-installation"
        path.write_text(json.dumps(config))

    def snapshot():
        return _inventory(root), _inventory(setup.location.parent)

    before = snapshot()
    assert ".git" in before[0]
    assert ".vcscore" not in before[0]
    message = f"unsupported {schema} schema"
    for activate in (False, True):
        with pytest.raises(WorkspaceInitError, match=message + ".*fresh directory"):
            sp.open(root, activate=activate)
        assert snapshot() == before
    with pytest.raises(WorkspaceInitError, match=message):
        initialize_workspace(root)
    assert snapshot() == before
    for args in (["init"], ["doctor", "--json"], ["task", "list"], ["run", "list"]):
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 1, (args, result.output, result.exception)
        assert message in result.output, result.output
        assert "fresh directory" in result.output, result.output
        assert snapshot() == before
