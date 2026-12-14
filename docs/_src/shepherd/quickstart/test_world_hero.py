"""Run the public examples byte-for-byte using installed Python and CLI entry points."""

import subprocess
from pathlib import Path


def _run(root: Path, *args: Path | str) -> str:
    result = subprocess.run(args, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout


def _write_snippet(root: Path, filename: str, section: str) -> Path:
    source = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    start = f"# --8<-- [start:{section}]\n"
    end = f"# --8<-- [end:{section}]"
    script = root / filename
    script.write_text(source.split(start, 1)[1].split(end, 1)[0], encoding="utf-8")
    return script


def test_local_task(tmp_path: Path, wheel_python: Path) -> None:
    """The packaged local example needs neither registration nor a project."""
    demo = _run(tmp_path, wheel_python.parent / "shepherd", "demo", "write", "offline-task")
    (tmp_path / "local.py").write_text(demo, encoding="utf-8")
    output = _run(tmp_path, wheel_python, "-I", "local.py")
    assert output.strip() == "world channel: retained outputs can be inspected before settlement"
    assert not (tmp_path / ".vcscore").exists()


def test_world_hero_runs_on_the_wheel(tmp_path: Path, wheel_python: Path) -> None:
    """A released static proposal is still readable after the script exits."""
    cli = wheel_python.parent / "shepherd"
    _run(tmp_path, cli, "init")
    _run(tmp_path, cli, "doctor")
    script = _write_snippet(tmp_path, "world_hero.py", "hero")
    output = _run(tmp_path, wheel_python, "-I", script)
    assert output.strip().splitlines() == ["['NOTE.txt']", "Hello from a Shepherd retained output."]
    assert "docs.note" in _run(tmp_path, cli, "run", "list")
    assert "advisory" in _run(tmp_path, cli, "run", "show", "--latest")
    assert "NOTE.txt" in _run(tmp_path, cli, "run", "changeset", "--latest")
    retained = _run(tmp_path, cli, "run", "changeset", "--latest", "--read", "NOTE.txt")
    assert "Hello from a Shepherd retained output." in retained
    assert not (tmp_path / "NOTE.txt").exists()


def test_jailed_grants(tmp_path: Path, wheel_python: Path) -> None:
    """The displayed signature and the selected two-binding output agree."""
    cli = wheel_python.parent / "shepherd"
    for name in ("docs/guide.md", "backend/app.py"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text("# project\n", encoding="utf-8")
    script = _write_snippet(tmp_path, "grants.py", "grants")
    _run(tmp_path, cli, "init", "--adopt", "worktree")
    _run(tmp_path, cli, "doctor")
    output = _run(tmp_path, wheel_python, "-I", script)
    assert output.strip().splitlines() == ["jail", "('backend/candidate.py',)", "# fix for #142"]
    assert "docs.fix" in _run(tmp_path, cli, "task", "list")
    description = _run(tmp_path, cli, "task", "show", "docs.fix")
    assert description.splitlines()[0] == "docs read-only / backend read-write"
    assert "Task docs.fix@" in description
    push = (wheel_python.parent / "vcs-core", "push")
    assert "Would materialize 1 " in _run(tmp_path, *push, "--dry-run")
    candidate = tmp_path / "backend/candidate.py"
    assert not candidate.exists()
    _run(tmp_path, *push)
    assert candidate.read_text(encoding="utf-8") == "# fix for #142"
    assert (tmp_path / "docs/guide.md").read_text(encoding="utf-8") == "# project\n"
