"""CLI adoption and checkout preserve Git's index and unreviewed project files."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from shepherd.cli import main as shepherd
from vcs_core.cli import main as core
from vcs_core.runtime_api import repository_path
from workspace_index_observation import git, preserved, seed_repository

import shepherd as sp


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use a real project and one private data home with no ambient Git rules."""
    project = tmp_path.resolve() / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS", raising=False)
    monkeypatch.setenv("VCS_CORE_HOME", str(project.parent / "history"))
    monkeypatch.setenv("VCS_CORE_CACHE_HOME", str(project.parent / "cache"))
    return project


def _command(project: Path, program: str, *args: str, refuse: bool = False) -> str:
    setup = args[0] == "init" and not refuse
    writer = Path(repository_path(project)) if args == ("push",) else None
    with preserved(project if setup else project.parent, project, setup=setup, writer_store=writer):
        result = CliRunner().invoke({"shepherd": shepherd, "vcs-core": core}[program], list(args))
    assert result.exit_code == (1 if refuse else 0), (program, args, result.exception, result.output)
    assert "Traceback" not in result.output
    return result.output


def _init(project: Path, program: str, source: str = "", *, refuse: bool = False) -> str:
    options = ["--backend", "copy"] if program == "shepherd" else ["--all"]
    if source:
        options.extend(["--adopt", source])
    result = _command(project, program, "init", *options, refuse=refuse)
    if refuse:
        assert not (project.parent / "history").exists()
        assert not (project / ".git/vcs-core").exists()
    else:
        assert "ws-" in result
    return result


@pytest.mark.parametrize("program", ["shepherd", "vcs-core"])
@pytest.mark.parametrize("split", [False, True], ids=["ordinary", "split"])
def test_index_observation_through_close(project: Path, program: str, split: bool) -> None:
    """A timestamp-only change invites an index refresh on every observational Git command."""
    note = project / "note"
    note.write_bytes(b"original")
    seed_repository(project, split=split)
    os.utime(note, (100, 100))
    assert git(project, "status", "--porcelain") == b""
    draft = project / "draft"
    draft.write_bytes(b"")
    git(project, "add", "draft")
    assert "git-index-dirty" in _init(project, program, "git-head", refuse=True)
    git(project, "rm", "--cached", "draft")
    draft.unlink()
    _init(project, program, "git-head")
    with preserved(project.parent, project), sp.open(project, activate=False) as ws:
        assert ws.read_text("note") == "original"
    with sp.open(project, backend="copy") as ws:
        ws.edit("note", "selected").select()
    with preserved(project.parent, project), sp.open(project, activate=False) as ws:
        assert ws.read_text("note") == "selected"
    assert "Physical writes: 1" in _command(project, "vcs-core", "status")
    assert json.loads(_command(project, "shepherd", "doctor", "--json"))["ok"]
    assert "Physical writes: 1" in _command(project, "vcs-core", "push", "--dry-run")
    assert json.loads(_command(project, "vcs-core", "push", "--dry-run", "--json"))["physical_writes"] == 1

    draft.write_bytes(b"intent")
    git(project, "add", "-N", "draft")
    draft.unlink()
    assert "intent-to-add" in _command(project, "vcs-core", "status")
    assert "intent-to-add" in _command(project, "shepherd", "doctor", "--json", refuse=True)
    refusal = json.loads(_command(project, "vcs-core", "push", "--dry-run", "--json", refuse=True))
    assert refusal["blocked"]
    assert "intent-to-add" in str(refusal["blockers"])
    assert "intent-to-add" in _command(project, "vcs-core", "push", refuse=True)
    assert note.read_bytes() == b"original"
    git(project, "rm", "-f", "--cached", "draft")
    assert "Physical writes: 1" in _command(project, "vcs-core", "push", "--dry-run")


@pytest.mark.parametrize("committed", [True, False], ids=["existing", "unborn"])
def test_indexed_input_blocks_every_adoption_before_setup(project: Path, committed: bool) -> None:
    """An absent intent and a genuine unstaged deletion can have identical porcelain status."""
    note = project / "note"
    if committed:
        note.write_text("old")
        seed_repository(project, split=True)
    else:
        git(project, "init", "--quiet", "--template=")

    def refuse(path: str, reason: str) -> None:
        for program, sources in (("shepherd", ("", "git-head", "worktree")), ("vcs-core", ("git-head", "worktree"))):
            for source in sources:
                output = _init(project, program, source, refuse=True)
                assert path in output
                assert reason in output
                assert "Resolve the Git index entry" in output

    note.write_text("new")
    git(project, "add", "note")
    refuse("note", "git-index-dirty")
    if committed:
        git(project, "restore", "--staged", "note")
        note.write_text("old")
    else:
        git(project, "rm", "--cached", "note")
        note.unlink()
    draft = project / "draft"
    draft.write_bytes(b"")
    git(project, "add", "draft")
    refuse("draft", "git-index-dirty")
    git(project, "rm", "--cached", "draft")
    draft.write_bytes(b"intent")
    git(project, "add", "-N", "draft")
    assert git(project, "status", "--porcelain", "--", "draft") == b" A draft\n"
    refuse("draft", "git-intent-to-add")
    draft.unlink()
    assert git(project, "status", "--porcelain", "--", "draft") == b" D draft\n"
    refuse("draft", "git-intent-to-add")

    git(project, "rm", "-f", "--cached", "draft")
    note.write_text("physical")
    draft.write_bytes(b"untracked")
    _init(project, "shepherd")
    with preserved(project.parent, project), sp.open(project, activate=False) as ws:
        assert ws.read_text("note") == "physical"
        assert ws.read_text("draft") == "untracked"
    assert "Physical writes: 0" in _command(project, "vcs-core", "push", "--dry-run")


@pytest.mark.parametrize("program", ["shepherd", "vcs-core"])
def test_clean_git_head_refuses_converted_bytes_and_worktree_preserves_them(project: Path, program: str) -> None:
    """Git reports clean even though its normalized content differs from the physical file."""
    (project / ".gitattributes").write_bytes(b"notes.txt text eol=crlf\n")
    note = project / "notes.txt"
    note.write_bytes(b"one\r\ntwo\r\n")
    seed_repository(project, split=True)
    assert git(project, "status", "--porcelain") == b""
    assert git(project, "show", "HEAD:notes.txt") == b"one\ntwo\n"
    assert git(project, "show", ":notes.txt") == b"one\ntwo\n"
    result = _init(project, program, "git-head", refuse=True)
    assert "notes.txt" in result
    assert "--adopt worktree" in result
    _init(project, program, "worktree")
    with preserved(project.parent, project), sp.open(project, activate=False) as ws:
        assert ws.read_text("notes.txt") == "one\r\ntwo\r\n"
    assert json.loads(_command(project, "vcs-core", "push", "--dry-run", "--json"))["physical_writes"] == 0
    assert note.read_bytes() == b"one\r\ntwo\r\n"
