"""Black-box ownership and informed confirmation across both management CLIs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from shepherd.cli import main
from vcs_core.runtime_api import initialize_project, workspace_info

import shepherd as sp


def _run(project: Path, *args: str, refused: bool = False, answer: str = "") -> str:
    command = [Path(sys.executable).with_name(args[0]), *args[1:]]
    result = subprocess.run(
        command, cwd=project, input=answer, timeout=100, check=False, text=True, capture_output=True
    )
    assert (result.returncode != 0) == refused, (result.stdout, result.stderr)
    assert "Traceback" not in result.stderr, result.stderr
    return result.stdout + result.stderr


def _init(project: Path) -> str:
    project.mkdir()
    (project / "note").write_bytes(b"keep\n")
    setup = initialize_project(project, adoption="worktree", require_git=True, init_git=True)
    assert setup.workspace_id
    return setup.workspace_id


def test_workspace_info_rejects_publication_during_observation(tmp_path: Path) -> None:
    """An active writer can advance an existing execution between the two reads."""
    project = tmp_path / "project"
    identifier = _init(project)
    with sp.open(project, backend="copy") as ws:
        proposal = ws.edit("note", "updated")

        def publish(key: str) -> dict[str, object]:
            assert key == identifier
            proposal.select()
            return {"pending_runs": []}

        with pytest.raises(RuntimeError, match="changed during inspection"):
            workspace_info(identifier, history=publish)
        current = json.loads(_run(tmp_path, "shepherd", "workspace", "info", identifier, "--json"))
        assert current["unpushed_files"] == ["note"]
        assert current["pending_runs"] == []


def test_cli_preview_respects_a_live_python_owner(tmp_path: Path) -> None:
    """Refuse a competing checkout while retaining inspection and the owner's own preview."""
    project = tmp_path / "project"
    identifier = _init(project)
    with sp.open(project, backend="copy") as ws:
        ws.edit("note", "selected").select()
        assert ws.mg.plan_push().physical_writes == 1
        assert identifier in _run(tmp_path, "shepherd", "workspace", "info", identifier)
        assert "Physical writes: 1" in _run(project, "vcs-core", "status")
        for flags in (("--dry-run",), ()):
            error = _run(project, "vcs-core", "push", *flags, refused=True)
            assert "session is active" in error
        result = json.loads(_run(project, "vcs-core", "push", "--dry-run", "--json", refused=True))
        assert result["blocked"]
        assert "session is active" in str(result["blockers"])
        assert result["physical_writes"] is None
        assert (project / "note").read_bytes() == b"keep\n"
    assert "Physical writes: 1" in _run(project, "vcs-core", "push", "--dry-run")
    _run(project, "vcs-core", "push")
    assert (project / "note").read_bytes() == b"selected"


def test_confirmed_deletion_binds_pending_and_selected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse a changed selection between display and confirmation, even with the same pending ID."""
    project = tmp_path / "user"
    key = _init(project)
    other = _init(tmp_path / "other")
    with sp.open(project, backend="copy") as ws:
        ws.edit("note", "first").select()
        pending = ws.edit("future", "undecided").run_ref
        assert (
            "active" in _run(tmp_path, "shepherd", "workspace", "delete", key, refused=True, answer=key + "\n").lower()
        )
    store = Path(str(workspace_info(key)["store_path"]))
    summary = _run(tmp_path, "shepherd", "workspace", "delete", key, refused=True, answer=other + "\n")
    assert pending in summary
    assert "unpushed files: ['note']" in summary
    assert store.is_dir()
    with monkeypatch.context() as patch:

        def change(*_args, **_kwargs):
            with sp.open(project, backend="copy") as ws:
                ws.edit("note", "second").select()
            return key

        patch.setattr("click.prompt", change)
        response = CliRunner().invoke(main, ["workspace", "delete", key])
        assert "stale" in response.output, (response.output, response.exception)
        assert response.exit_code != 0
    assert store.is_dir()
    assert pending in _run(tmp_path, "shepherd", "workspace", "delete", key, answer=key + "\n")
    assert not store.exists()
    assert (project / "note").read_bytes() == b"keep\n"
    assert (project / ".git/HEAD").is_file()
    assert workspace_info(other)["state"] == "attached"


@pytest.mark.parametrize("cli", ["vcs-core", "shepherd"])
def test_explicit_separation_and_detached_delete_preserve_successor(tmp_path: Path, cli: str) -> None:
    """A new independently admitted checkout cannot inherit or lose another workspace's history."""
    project = tmp_path / "user"
    key = _init(project)
    project.rename(tmp_path / "preserved")
    project.mkdir()
    (project / "own").write_text("unrelated")
    subprocess.run(["git", "init", "--template="], cwd=project, check=True)
    assert key in _run(project, cli, "init", refused=True)
    adopt = ["--adopt", "worktree", "--all"] if cli == "vcs-core" else ["--backend", "copy"]
    result = _run(project, cli, "init", "--fresh-after", key, *adopt)
    assert "ws-" in result
    rows = json.loads(_run(tmp_path, "shepherd", "workspace", "list", "--json"))
    assert len(rows) == 2
    successor = next(row["workspace_id"] for row in rows if row["workspace_id"] != key)
    assert workspace_info(key)["state"] == "detached"
    assert workspace_info(successor)["state"] == "attached"
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in project.rglob("*") if p.is_file()}
    _run(tmp_path, "shepherd", "workspace", "delete", key, answer=key + "\n")
    assert before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in project.rglob("*") if p.is_file()}
    assert workspace_info(successor)["state"] == "attached"
    assert (tmp_path / "preserved/note").read_bytes() == b"keep\n"


@pytest.mark.parametrize("cli", ["vcs-core", "shepherd"])
def test_fresh_start_never_overrides_a_lost_locator(tmp_path: Path, cli: str) -> None:
    """A missing marker alone does not establish detachment or deletion eligibility."""
    project = tmp_path / "user"
    key = _init(project)
    marker = next((project / ".git/vcs-core/projects").iterdir())
    marker.unlink()
    _run(project, cli, "init", "--fresh-after", key, refused=True)
    assert workspace_info(key)["state"] == "unknown"
    _run(tmp_path, "shepherd", "workspace", "delete", key, answer=key + "\n", refused=True)
    assert not marker.exists()
    assert Path(str(workspace_info(key)["store_path"])).is_dir()


def test_both_initializers_report_unadopted_store(tmp_path: Path) -> None:
    """An unadopted project's original physical files are outside saved history."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "note").write_text("private")
    subprocess.run(["git", "init", "--template="], cwd=project, check=True)
    assert "No files adopted" in _run(project, "vcs-core", "init")
    assert "Existing files are not saved" in _run(project, "shepherd", "init")
    assert "no adopted files" in _run(project, "shepherd", "doctor", "--json", refused=True)
    _run(project, "shepherd", "init", "--adopt", "worktree", refused=True)
    assert (project / "note").read_text() == "private"


@pytest.mark.parametrize("recreated", [True, False])
def test_recreated_project_prefix_requires_exact_separation(tmp_path: Path, recreated: bool) -> None:
    """Only a proven replacement under unchanged Git administration can release a prefix."""
    root = tmp_path / "main"
    root.mkdir()
    project = root / "prefix"
    subprocess.run(["git", "init", "--template="], cwd=root, check=True)
    key = _init(project)
    info = workspace_info(key)
    old = str(info["attachment_id"])
    target = tmp_path / "restored"
    args = ["shepherd", "workspace", "restore", key, str(target)]
    _run(tmp_path, *args, "--retire-attachment", old, refused=True)
    project.rename(tmp_path / "preserved")
    if recreated:
        project.mkdir()
        (project / "other").write_text("keep too")
    report = _run(tmp_path, "shepherd", "workspace", "info", key)
    assert f"--retire-attachment {old}" in report
    _run(tmp_path, "shepherd", "workspace", "delete", key, answer=key + "\n", refused=True)
    _run(tmp_path, *args, refused=True)
    _run(tmp_path, *args, "--retire-attachment", "att-" + "0" * 32, refused=True)
    assert not target.exists()
    assert workspace_info(key)["state"] == "unknown"
    _run(tmp_path, *args, "--retire-attachment", old)
    assert (target / "note").read_bytes() == b"keep\n"
    if recreated:
        assert (project / "other").read_text() == "keep too"
    else:
        assert not project.exists()
        project.mkdir()
    assert (tmp_path / "preserved/note").read_text() == "keep\n"
    assert workspace_info(key)["state"] == "attached"
    assert workspace_info(key)["attachment_id"] != old
    assert key not in _run(project, "shepherd", "init", "--backend", "copy")


@pytest.mark.parametrize("cli", ["shepherd", "vcs-core"])
def test_setup_retirement_preserves_incomplete_store(tmp_path: Path, cli: str) -> None:
    """An exact ID may retire an interrupted setup without deleting partial evidence."""
    project = tmp_path / "original"
    project.mkdir()
    (project / "note").write_text("first")
    source = """
import os, sys
from pathlib import Path
from vcs_core.runtime_api import Store,initialize_project
Store.begin_operation=lambda *a,**kw: os._exit(89)
initialize_project(Path.cwd(),adoption="worktree",require_git=True,init_git=True)
"""
    assert subprocess.run([sys.executable, "-I", "-c", source], cwd=project, check=False, timeout=90).returncode == 89
    (row,) = json.loads(_run(tmp_path, "shepherd", "workspace", "list", "--json"))
    assert row["state"] == "incomplete"
    key = row["workspace_id"]
    path = Path(str(workspace_info(key)["store_path"]))
    (project / "note").write_text("later")
    _run(project, "shepherd", "init", "--resume", key, refused=True)
    for _ in range(2):
        _run(tmp_path, cli, "init", "--retire-setup", key)
    assert path.exists()
    assert workspace_info(key)["state"] == "retired"
    assert key not in _run(project, "shepherd", "init", "--backend", "copy")
    assert (project / "note").read_text() == "later"
