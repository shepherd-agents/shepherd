"""File-only preview, repair and correction must not depend on loading execution plugins."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib
from vcs_core import VcsCore
from vcs_core.config import load_config
from vcs_core.discovery import SubstrateResolutionError
from vcs_core.runtime_api import initialize_project
from vcs_core.testing import read_checkpoint, read_materialization_run

import shepherd as sp


def _core(project: Path, *args: str) -> str:
    result = subprocess.run(
        [Path(sys.executable).with_name("vcs-core"), *args],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
        timeout=100,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return result.stdout


MISSING = '[bindings.missing]\ntype = "absent_test_driver"\n'
MALFORMED = "[bad"
VALID = '[bindings.filesystem]\ntype = "filesystem"\nbackend = "copy"\n'


@pytest.mark.parametrize("config", [MALFORMED, MISSING, VALID], ids=["malformed", "unavailable", "valid"])
def test_correct_managed_config_after_interruption_and_restore(tmp_path: Path, config: str) -> None:
    """Re-admit from the protected input across physical and process boundaries."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "a").write_text("first")
    (project / "zzz").write_text("old")
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert setup.workspace_id
    (project / "a").write_text("local")
    with sp.open(project, backend="copy") as ws:
        ws.edit("vcscore.toml", config).select()
        ws.edit("a", sp.FROM_CHECKOUT).select()
        ws.edit("zzz", "new").select()
    preview = json.loads(_core(project, "push", "--dry-run", "--json"))
    assert preview["physical_writes"] == 2
    assert {p["path"]: p["action"] for p in preview["files"]} == {
        "a": "matching",
        "vcscore.toml": "create",
        "zzz": "replace",
    }
    _interrupt_and_finish(project, config, before="old", after="new")
    shutil.rmtree(project)
    restored = tmp_path / "restored"
    subprocess.run(
        [Path(sys.executable).with_name("shepherd"), "workspace", "restore", setup.workspace_id, restored],
        cwd=tmp_path,
        check=True,
        timeout=90,
    )
    assert (restored / "vcscore.toml").read_text() == config
    assert "Physical writes: 0" in _core(restored, "push", "--dry-run")
    # Prove the fixture really prevents execution through current configuration.
    # Unknown top-level TOML tables alone are ignored by the config model.
    if config != VALID:
        failed = subprocess.run(
            [Path(sys.executable).with_name("vcs-core"), "activate"],
            cwd=restored,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
        assert failed.returncode == 1
        diagnostic = failed.stdout + failed.stderr
        assert "vcscore.toml" in diagnostic
        assert "Traceback" not in diagnostic
        if config == MISSING:
            assert "absent_test_driver" in diagnostic
        assert (restored / "vcscore.toml").read_text() == config
    if config == MISSING:
        with pytest.raises(SubstrateResolutionError, match="absent_test_driver"):
            VcsCore.from_config(str(restored))
    elif config == MALFORMED:
        with pytest.raises(tomllib.TOMLDecodeError):
            VcsCore.from_config(str(restored))
    else:
        assert load_config(str(restored)).bindings["filesystem"].binding_options() == {"backend": "copy"}
    with sp.open(restored, backend="copy") as ws:
        ws.edit("vcscore.toml", "# corrected\n").select()
        ws.edit("zzz", "after restore").select()
    assert "Physical writes: 2" in _core(restored, "push", "--dry-run")
    _interrupt_and_finish(restored, "# corrected\n", before="new", after="after restore")
    assert (restored / "vcscore.toml").read_text() == "# corrected\n"
    assert VcsCore.from_config(str(restored)).workspace_id == setup.workspace_id
    assert json.loads(_core(restored, "push", "--dry-run", "--json"))["physical_writes"] == 0


def _interrupt_and_finish(project: Path, config: str, *, before: str, after: str) -> None:
    """Stop after physical configuration replacement and finish from the same protected input."""
    source = """
import os
from vcs_core.cli import main
from vcs_core.testing import workspace_materialization_module as materialization
from vcs_core import VcsCore
def unavailable(*args,**kwargs):
    raise AssertionError("Unexpected configuration load")
VcsCore.from_config=unavailable
original=materialization.Staging.write
def stop(self,root,before,data,mode):
    original(self,root,before,data,mode)
    if before.path=="vcscore.toml":
        os._exit(73)
materialization.Staging.write=stop
main(["push"])
"""
    assert subprocess.run([sys.executable, "-I", "-c", source], cwd=project, check=False, timeout=90).returncode == 73
    written = project / "vcscore.toml"
    assert written.read_text() == config
    first = written.stat()
    assert (project / "zzz").read_text() == before
    store = VcsCore(str(project)).store
    ledger = read_materialization_run(store.repo_path)
    assert ledger is not None
    (unit,) = ledger.planned_unit_ids
    planned_checkpoint = ledger.unit_state[unit]["checkpoint_oid"]
    assert read_checkpoint(store._repo)[0] != planned_checkpoint
    _core(project, "recover-materialization", "--mode", "repair")
    assert (project / "zzz").read_text() == after
    assert read_checkpoint(store._repo)[0] == planned_checkpoint
    assert read_materialization_run(store.repo_path) is None
    assert "No materialization" in _core(project, "recover-materialization", "--mode", "repair")
    assert os.path.samestat(first, written.stat())
    assert first.st_mtime_ns == written.stat().st_mtime_ns
    assert "Physical writes: 0" in _core(project, "status")
    assert "Physical writes: 0" in _core(project, "push")


@pytest.mark.parametrize("kind", ["empty", "committed", "nested", "linked"])
def test_management_across_git_layouts(tmp_path: Path, kind: str) -> None:
    """A newly registered task and edit survive reopening the same physical prefix."""
    root = tmp_path / "root"
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "--template=")
    project = root
    if kind == "nested":
        project = root / "prefix"
        project.mkdir()
    if kind != "empty":
        (project / "doc").write_text("original")
        git("add", ".")
        git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "first",
        )
    if kind == "linked":
        project = tmp_path / "linked"
        git("worktree", "add", "--detach", str(project))
    shell = Path(sys.executable).with_name("shepherd")

    def command(*args: str) -> str:
        return subprocess.check_output([shell, *args], cwd=project, text=True, timeout=90)

    init = command("init", "--backend", "copy")
    with sp.open(project, backend="copy") as ws:
        identifier = ws.ref.id
        assert identifier in init
        task = ws.tasks.register(
            sp.AgentSpec(
                name="reader", instructions="Read the files.", parameters={"repo": sp.May[sp.GitRepo, sp.ReadOnly]}
            )
        )
        assert task.task_ref == "reader@v1"
        pending = ws.edit("doc", "edited").run_ref
    assert identifier in _core(project, "init")
    assert identifier in command("init")
    with sp.open(project, backend="copy") as ws:
        assert ws.ref.id == identifier
        assert ws.tasks.list()
        ws.runs[pending].select()
    assert json.loads(_core(project, "push", "--dry-run", "--json"))["physical_writes"] == 1
    _core(project, "push")
    assert (project / "doc").read_text() == "edited"
    assert "Physical writes: 0" in _core(project, "status")
    assert "Physical writes: 0" in _core(project, "push")
    if kind == "linked":
        assert (root / "doc").read_text() == "original"
