"""Run the rendered blocks in fresh processes using installed entry points."""

import subprocess
from pathlib import Path

import pytest


def _run(root: Path, *args: Path | str) -> str:
    result = subprocess.run(args, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout


def _snippet(filename: str, section: str) -> str:
    source = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    start = f"# --8<-- [start:{section}]\n"
    end = f"# --8<-- [end:{section}]"
    return source.split(start, 1)[1].split(end, 1)[0]


def test_local_task(tmp_path: Path, wheel_python: Path) -> None:
    """The packaged local example needs neither registration nor a project."""
    demo = _run(tmp_path, wheel_python.parent / "shepherd", "demo", "write", "offline-task")
    (tmp_path / "local.py").write_text(demo, encoding="utf-8")
    output = _run(tmp_path, wheel_python, "-I", "local.py")
    assert output.strip() == "world channel: retained outputs can be inspected before settlement"
    assert not (tmp_path / ".vcscore").exists()


def test_world_hero_runs_on_the_wheel(tmp_path: Path, wheel_python: Path) -> None:
    """One developer reviews, edits the script and continues before and after checkout."""
    cli = wheel_python.parent / "shepherd"
    push = (wheel_python.parent / "vcs-core", "push")
    script = tmp_path / "demo.py"
    script.write_text(_snippet("world_hero.py", "hero"), encoding="utf-8")
    _run(tmp_path, cli, "init")
    _run(tmp_path, cli, "doctor")
    output = _run(tmp_path, wheel_python, "demo.py")
    run, paths, message = output.strip().splitlines()
    assert paths == "('NOTE.txt',)"
    assert message == "Ready for review."
    assert run in _run(tmp_path, cli, "run", "list", "--json")
    assert "NOTE.txt" in _run(tmp_path, cli, "run", "changeset", run)
    assert message in _run(tmp_path, cli, "run", "changeset", run, "--read", "NOTE.txt")
    _run(tmp_path, cli, "run", "select", run)
    prior = tmp_path / "NOTE.txt"
    assert not prior.exists()
    second = _run(tmp_path, wheel_python, "-I", "-c", _snippet("edit.py", "edit"))
    chosen, text = second.strip().splitlines()
    assert text == "Reviewed by the team."
    _run(tmp_path, cli, "run", "select", chosen)
    _run(tmp_path, *push, "--dry-run")
    assert not prior.exists()
    _run(tmp_path, *push)
    assert prior.read_bytes() == b"Reviewed by the team.\n"
    changed = script.read_text(encoding="utf-8").replace("Ready for review.", "Draft ready.")
    script.write_text(changed, encoding="utf-8")
    new = _run(tmp_path, wheel_python, "demo.py")
    next_run, _, message = new.strip().splitlines()
    assert message == "Draft ready."
    local = _run(tmp_path, wheel_python, "-I", "-c", _snippet("local_edit.py", "local"))
    driver, paths = local.strip().splitlines()
    assert paths == "('demo.py',)"
    _run(tmp_path, cli, "run", "select", driver)
    _run(tmp_path, cli, "run", "apply", next_run)
    _run(tmp_path, *push)
    assert prior.read_bytes() == b"Draft ready.\n"
    assert script.read_text(encoding="utf-8") == changed
    assert "Materialized 0 operations" in _run(tmp_path, *push)
    assert not (tmp_path / ".vcscore/prepared-runtime").exists()


def test_declaration_only(tmp_path: Path, wheel_python: Path) -> None:
    """Importing and registering instructions does not start a provider."""
    cli = wheel_python.parent / "shepherd"
    (tmp_path / "README.md").write_text("# Example\n", encoding="utf-8")
    (tmp_path / "declare.py").write_text(_snippet("instructions.py", "declare"), encoding="utf-8")
    _run(tmp_path, cli, "init")
    for _ in range(2):
        assert _run(tmp_path, wheel_python, "declare.py").strip() == "improve_readme@v1"
    notebook = _snippet("declaration_data.py", "data")
    assert _run(tmp_path, wheel_python, "-I", "-c", notebook).strip() == "improve_readme@v1"
    assert "repo read-write" in _run(tmp_path, cli, "task", "show", "improve_readme@v1")
    assert not (tmp_path / ".vcscore/prepared-runtime").exists()


@pytest.mark.prepared_native
def test_jailed_grants(tmp_path: Path, wheel_python: Path) -> None:
    """The displayed signature and the selected two-binding output agree."""
    cli = wheel_python.parent / "shepherd"
    for name in ("docs/guide.md", "backend/app.py"):
        (tmp_path / name).parent.mkdir()
        (tmp_path / name).write_text("# project\n", encoding="utf-8")
    for filename, section in (("tasks.py", "body"), ("grants.py", "grants")):
        (tmp_path / filename).write_text(_snippet(filename, section), encoding="utf-8")
    _run(tmp_path, cli, "init", "--adopt", "worktree")
    _run(tmp_path, cli, "doctor", "python")
    output = _run(tmp_path, wheel_python, "-I", "grants.py")
    run, *lines = output.strip().splitlines()
    assert lines == ["jail", "('backend/candidate.py',)", "# project fix for #142"]
    assert "tasks.fix" in _run(tmp_path, cli, "task", "list")
    description = _run(tmp_path, cli, "task", "show", "tasks.fix")
    assert description.splitlines()[0] == "docs read-only / backend read-write"
    assert "Task tasks.fix@" in description
    _run(tmp_path, cli, "run", "select", run)
    push = (wheel_python.parent / "vcs-core", "push")
    assert "Would materialize 1 " in _run(tmp_path, *push, "--dry-run")
    candidate = tmp_path / "backend/candidate.py"
    assert not candidate.exists()
    _run(tmp_path, *push)
    assert candidate.read_bytes() == b"# project fix for #142\n"
    assert (tmp_path / "docs/guide.md").read_text(encoding="utf-8") == "# project\n"
