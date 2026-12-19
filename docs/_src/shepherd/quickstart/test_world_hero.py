"""Run the rendered blocks in fresh processes using installed entry points."""

import json
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep durable installation history outside the example and the developer's data home."""
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setenv("VCS_CORE_HOME", str(tmp_path / "data"))
    return root


def _run(root: Path, *args: Path | str) -> str:
    result = subprocess.run(args, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr + result.stdout
    return result.stdout


def _snippet(filename: str, section: str) -> str:
    source = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    start = f"# --8<-- [start:{section}]\n"
    end = f"# --8<-- [end:{section}]"
    return source.split(start, 1)[1].split(end, 1)[0]


def test_local_task(project: Path, wheel_python: Path) -> None:
    """The packaged local example needs neither registration nor a project."""
    demo = _run(project, wheel_python.parent / "shepherd", "demo", "write", "offline-task")
    (project / "local.py").write_text(demo, encoding="utf-8")
    output = _run(project, wheel_python, "-I", "local.py")
    assert output.strip() == "world channel: retained outputs can be inspected before settlement"
    assert not (project / ".vcscore").exists()


def test_world_hero_runs_on_the_wheel(project: Path, wheel_python: Path) -> None:
    """One developer reviews, edits the script and continues before and after checkout."""
    cli = wheel_python.parent / "shepherd"
    push = (wheel_python.parent / "vcs-core", "push")
    script = project / "demo.py"
    script.write_text(_snippet("world_hero.py", "hero"), encoding="utf-8")
    _run(project, cli, "init")
    _run(project, cli, "doctor")
    output = _run(project, wheel_python, "demo.py")
    location, run, paths, message = output.strip().splitlines()
    workspace_id, directory = location.split(" ", 1)
    assert Path(directory) == project.resolve()
    assert paths == "('NOTE.txt',)"
    assert message == "Ready for review."
    assert run in _run(project, cli, "run", "list", "--json")
    assert "NOTE.txt" in _run(project, cli, "run", "changeset", run)
    assert message in _run(project, cli, "run", "changeset", run, "--read", "NOTE.txt")
    _run(project, cli, "run", "select", run)
    review = _run(project, wheel_python, "-I", "-c", _snippet("reopen.py", "reopen"), workspace_id, run)
    assert review.splitlines() == ["retained selected", "Ready for review."]
    prior = project / "NOTE.txt"
    assert not prior.exists()
    second = _run(project, wheel_python, "-I", "-c", _snippet("edit.py", "edit"))
    chosen, text = second.strip().splitlines()
    assert text == "Reviewed by the team."
    _run(project, cli, "run", "select", chosen)
    _run(project, *push, "--dry-run")
    assert not prior.exists()
    _run(project, *push)
    assert prior.read_bytes() == b"Reviewed by the team.\n"
    changed = script.read_text(encoding="utf-8").replace("Ready for review.", "Draft ready.")
    script.write_text(changed, encoding="utf-8")
    new = _run(project, wheel_python, "demo.py")
    saved, next_run, _, message = new.strip().splitlines()
    assert saved == location
    assert message == "Draft ready."
    local = _run(project, wheel_python, "-I", "-c", _snippet("local_edit.py", "local"))
    driver, paths = local.strip().splitlines()
    assert paths == "('demo.py',)"
    _run(project, cli, "run", "select", driver)
    _run(project, cli, "run", "apply", next_run)
    _run(project, *push)
    assert prior.read_bytes() == b"Draft ready.\n"
    assert script.read_text(encoding="utf-8") == changed
    assert "Materialized 0 operations" in _run(project, *push)
    info = json.loads(_run(project, cli, "workspace", "info", workspace_id, "--json"))
    assert info["sizes"]["prepared-runtime"] == 0


def test_declaration_only(project: Path, wheel_python: Path) -> None:
    """Importing and registering instructions does not start a provider."""
    cli = wheel_python.parent / "shepherd"
    (project / "README.md").write_text("# Example\n", encoding="utf-8")
    (project / "declare.py").write_text(_snippet("instructions.py", "declare"), encoding="utf-8")
    _run(project, cli, "init")
    for _ in range(2):
        assert _run(project, wheel_python, "declare.py").strip() == "improve_readme@v1"
    notebook = _snippet("declaration_data.py", "data")
    assert _run(project, wheel_python, "-I", "-c", notebook).strip() == "improve_readme@v1"
    assert "repo read-write" in _run(project, cli, "task", "show", "improve_readme@v1")
    (item,) = json.loads(_run(project, cli, "workspace", "list", "--json"))
    info = json.loads(_run(project, cli, "workspace", "info", item["workspace_id"], "--json"))
    assert info["sizes"]["prepared-runtime"] == 0


def test_settings_example(project: Path, wheel_python: Path) -> None:
    """The selected proposal keeps French and the checkout still has light mode."""
    initial = '{"theme":"light","language":"fr"}\n'
    fixture = project / "settings.json"
    fixture.write_text(initial, encoding="utf-8")
    _run(project, wheel_python.parent / "shepherd", "init")
    text = _run(project, wheel_python, "-I", "-c", _snippet("settings.py", "settings"))
    assert text.splitlines()[-1] == "{'theme': 'dark', 'language': 'fr'}"
    assert fixture.read_text(encoding="utf-8") == initial


@pytest.mark.prepared_native
def test_jailed_grants(project: Path, wheel_python: Path) -> None:
    """The displayed signature and the selected two-binding output agree."""
    cli = wheel_python.parent / "shepherd"
    for name in ("docs/guide.md", "backend/app.py"):
        (project / name).parent.mkdir()
        (project / name).write_text("# project\n", encoding="utf-8")
    for filename, section in (("tasks.py", "body"), ("grants.py", "grants")):
        (project / filename).write_text(_snippet(filename, section), encoding="utf-8")
    _run(project, cli, "init", "--adopt", "worktree")
    _run(project, cli, "doctor", "python")
    output = _run(project, wheel_python, "-I", "grants.py")
    run, *lines = output.strip().splitlines()
    assert lines == ["jail", "('backend/candidate.py',)", "# project fix for #142"]
    assert "tasks.fix" in _run(project, cli, "task", "list")
    description = _run(project, cli, "task", "show", "tasks.fix")
    assert description.splitlines()[0] == "docs read-only / backend read-write"
    assert "Task tasks.fix@" in description
    _run(project, cli, "run", "select", run)
    push = (wheel_python.parent / "vcs-core", "push")
    assert "Would materialize 1 " in _run(project, *push, "--dry-run")
    candidate = project / "backend/candidate.py"
    assert not candidate.exists()
    _run(project, *push)
    assert candidate.read_bytes() == b"# project fix for #142\n"
    assert (project / "docs/guide.md").read_text(encoding="utf-8") == "# project\n"
