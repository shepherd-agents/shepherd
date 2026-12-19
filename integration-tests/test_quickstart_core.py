"""Run the published quickstart and examples in generated, isolated projects."""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import re
import runpy
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib
from click.testing import CliRunner
from shepherd.cli import main as shepherd_cli

import shepherd as sp

REPO = Path(__file__).resolve().parents[1]
QUICKSTART_EXAMPLES = REPO / "examples" / "quickstart"


def test_quickstart_templates_match_checked_in_examples() -> None:
    """The generator templates and checked-in examples must not drift."""
    templates = importlib.resources.files("shepherd.templates.quickstart")
    for filename in ("offline_task.py", "world_channel.py", "claude_readme.py", "agent_task.py"):
        assert templates.joinpath(filename).read_text(encoding="utf-8") == (QUICKSTART_EXAMPLES / filename).read_text(
            encoding="utf-8"
        )


@pytest.mark.parametrize("demo", ["quickstart", "agent-task", "claude-readme"])
def test_worker_free_demos_include_setup_instructions(demo: str) -> None:
    """The first workflow and agent examples need no interpreter layer."""
    result = CliRunner().invoke(shepherd_cli, ["demo", "write", demo])
    assert result.exit_code == 0, result.output
    doctor = "shepherd doctor" if demo == "quickstart" else "shepherd doctor claude"
    assert "shepherd runtime install" not in result.output
    assert result.output.index("shepherd init") < result.output.index(doctor)


def test_quickstart_generator_emits_compilable_demo() -> None:
    """`sp demo write quickstart` emits a compilable standalone script."""
    result = CliRunner().invoke(shepherd_cli, ["demo", "write", "quickstart"])

    assert result.exit_code == 0, result.output
    assert "import shepherd as sp" in result.output
    compile(result.output, "<sp demo write quickstart>", "exec")


def test_agent_task_generator_emits_compilable_demo() -> None:
    """`sp demo write agent-task` emits a compilable typed script."""
    result = CliRunner().invoke(shepherd_cli, ["demo", "write", "agent-task"])

    assert result.exit_code == 0, result.output
    assert "import shepherd as sp" in result.output
    assert "def write_program(" in result.output
    assert "@sp.agent" in result.output
    assert "workspace.tasks.register(write_program)" in result.output
    compile(result.output, "<sp demo write agent-task>", "exec")


def test_generated_agent_task_import_is_provider_side_effect_free(tmp_path: Path, monkeypatch) -> None:
    """Importing the generated driver exposes helpers without probing auth or opening a workspace."""
    result = CliRunner().invoke(shepherd_cli, ["demo", "write", "agent-task"])
    assert result.exit_code == 0, result.output
    generated = tmp_path / "agent_task.py"
    generated.write_text(result.output, encoding="utf-8")

    def unexpected(*_args, **_kwargs):
        pytest.fail("generated driver import must not perform provider or workspace work")

    monkeypatch.setattr(shutil, "which", unexpected)
    monkeypatch.setattr(sp, "open", unexpected)
    namespace = runpy.run_path(str(generated))
    assert callable(namespace["register_task"])
    assert callable(namespace["main"])


def test_generated_agent_task_registers_its_exact_source(tmp_path: Path) -> None:
    """The generated public helper performs real declaration registration without provider execution."""
    result = CliRunner().invoke(shepherd_cli, ["demo", "write", "agent-task"])
    assert result.exit_code == 0, result.output
    generated = tmp_path / "agent_task.py"
    generated.write_text(result.output, encoding="utf-8")
    namespace = runpy.run_path(str(generated))

    root = tmp_path / "workspace"
    root.mkdir()
    init_result = CliRunner().invoke(shepherd_cli, ["init", str(root)])
    assert init_result.exit_code == 0, init_result.output
    with sp.open(root) as workspace:
        task = namespace["register_task"](workspace)
        version = task.definition
        assert task.task_ref == "write_program@v1"
        assert version.contract == namespace["write_program"].contract
        assert not (Path(workspace.mg.store.repo_path) / "prepared-runtime").exists()

    assert version.task_id == "write_program"
    assert version.kind == "agent"
    assert version.may_default == "ReadWrite"
    assert "shepherd.derived_from_callable" not in version.metadata
    contract = version.contract.to_json()
    assert [parameter["name"] for parameter in contract["parameters"]] == ["repo", "prompt", "output_path"]
    assert contract["parameters"][0]["grant"]["clauses"] == [{"binding_ref": "workspace", "mutates": True}]


def test_requirements_dev_pins_local_quickstart_closure() -> None:
    """The local pip install closure must stay explicit and editable."""
    expected = {
        "shepherd",
        "shepherd-core",
        "shepherd-dialect",
        "shepherd-export",
        "shepherd-kernel-v3-reference",
        "shepherd-providers",
        "shepherd-runtime",
        "shepherd2",
        "commons-vcs",
        "vcs-core",
    }
    assert _editable_project_names(REPO / "requirements-dev.txt") == expected


def test_offline_quickstart_example_runs() -> None:
    """The offline task quickstart runs without `.vcscore` or provider keys."""
    proc = subprocess.run(
        [sys.executable, str(QUICKSTART_EXAMPLES / "offline_task.py")],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "retained outputs can be inspected" in proc.stdout


def test_world_channel_quickstart_runs_from_initialized_workspace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The demo leaves a proposal pending and prints executable exact review commands."""
    root = tmp_path / "workspace"
    root.mkdir()
    demo = root / "demo.py"
    generated = CliRunner().invoke(shepherd_cli, ["demo", "write", "quickstart"])
    assert generated.exit_code == 0, generated.output
    demo.write_text(generated.output, encoding="utf-8")
    init_result = CliRunner().invoke(shepherd_cli, ["init", str(root)])
    assert init_result.exit_code == 0, init_result.output

    def inventory() -> dict[str, str]:
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file()
        }

    monkeypatch.chdir(root)
    before = inventory()
    readiness = CliRunner().invoke(shepherd_cli, ["doctor", "--json"])
    assert readiness.exit_code == 0, readiness.output
    checks = {item["name"]: item["status"] for item in json.loads(readiness.output)["checks"]}
    for check in ("workspace", "declarations", "proposals"):
        assert checks[check] == "passed"
    assert checks["prepared-python"] == checks["claude"] == "untested"
    assert inventory() == before

    proc = subprocess.run(
        [sys.executable, "-I", str(demo)],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["status"] == "retained"
    assert summary["output_state"] == "unconsumed"
    assert summary["changed_paths"] == ["SHEPHERD_QUICKSTART.txt"]
    assert summary["preview"] == "Hello from a Shepherd retained output.\n"
    assert summary["run_ref"] in summary["inspect"]
    assert summary["workspace_id"] in init_result.output
    assert Path(summary["workspace_path"]) == root.resolve()
    with sp.open(root, activate=False) as view:
        assert view.ref.id == summary["workspace_id"]
        assert not (Path(view.mg.store.repo_path) / "prepared-runtime").exists()
        assert view.runs[summary["run_ref"]].output_state == "unconsumed"
    assert not (root / "SHEPHERD_QUICKSTART.txt").exists()

    show = CliRunner().invoke(shepherd_cli, ["run", "show", "--latest", "--json"])
    assert show.exit_code == 0, show.output
    assert json.loads(show.output)["run_ref"] == summary["run_ref"]
    _click(*shlex.split(summary["inspect"])[1:])
    _click(*shlex.split(summary["keep"])[1:])
    check = _readme_python("## Quickstart", "### Compare two proposals")[1]
    observed = _python(root, check, summary["workspace_id"], summary["run_ref"])
    assert "retained selected" in observed
    assert json.loads(_click("run", "show", summary["run_ref"], "--json"))["status"] == "retained"
    (resolved,) = json.loads(_click("run", "outputs", summary["run_ref"], "--json"))
    assert resolved["state"] == "selected"
    refused = CliRunner().invoke(shepherd_cli, shlex.split(summary["discard"])[1:])
    assert refused.exit_code != 0
    assert "unconsumed" in refused.output
    assert not (root / "SHEPHERD_QUICKSTART.txt").exists()


def _editable_project_names(requirements_path: Path) -> set[str]:
    names: set[str] = set()
    for raw_line in requirements_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.startswith("-e "):
            raise AssertionError(f"requirements-dev.txt must use editable local paths only, got {line!r}")
        raw_path = line.removeprefix("-e ").strip()
        path_part = raw_path.split("[", 1)[0]
        pyproject = REPO.joinpath(path_part).joinpath("pyproject.toml")
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        names.add(data["project"]["name"])
    return names


def _readme_python(start: str, end: str) -> list[str]:
    section = (REPO / "README.md").read_text(encoding="utf-8").split(start, 1)[1].split(end, 1)[0]
    return re.findall(r"```python\n(.*?)```", section, re.DOTALL)


def _click(*args: str) -> str:
    result = CliRunner().invoke(shepherd_cli, list(args))
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def _python(project: Path, source: str, *args: str) -> str:
    result = subprocess.run(
        [sys.executable, "-I", "-c", source, *args],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _push(project: Path, *, preview: bool = False, refuse: bool = False) -> str:
    command = [Path(sys.executable).with_name("vcs-core"), "push"]
    if preview:
        command.append("--dry-run")
    result = subprocess.run(command, cwd=project, capture_output=True, text=True, check=False, timeout=120)
    assert (result.returncode != 0) is refuse, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    return result.stdout + result.stderr


def test_readme_settings_and_pinned_editor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Execute the comparison and external editor examples verbatim across client restarts."""
    monkeypatch.chdir(tmp_path)
    initial = '{"theme":"light","language":"fr"}\n'
    path = tmp_path / "settings.json"
    path.write_text(initial)
    _click("init")
    comparison, pinned = _readme_python("### Compare two proposals", "### Capture a local edit")
    _python(tmp_path, comparison)
    saved = _python(tmp_path, pinned + '\nprint(*edit_settings(lambda text: text.replace("fr", "it")))')
    workspace_id, run_id = saved.strip().split()
    with sp.open(".", activate=False) as ws:
        assert ws.ref.id == workspace_id
        assert ws.read_json("settings.json") == {"theme": "dark", "language": "fr"}
        run = ws.runs[run_id]
        assert run.read_json("settings.json") == {"theme": "dark", "language": "it"}
        assert run.output_state == "unconsumed"
    assert path.read_text() == initial


def test_generated_driver_recover_two_successive_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Save later work outside the project and complete the reviewed checkout before recapture."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    driver = project / "demo.py"
    original = _click("demo", "write", "quickstart")
    driver.write_text(original)
    _click("init")
    first = json.loads(_python(project, original))
    reviewed = original.replace("Hello from", "A second note from")
    assert reviewed != original
    driver.write_text(reviewed)
    second = json.loads(_python(project, driver.read_text()))
    assert first["run_ref"] != second["run_ref"]
    assert second["preview"].startswith("A second note from")
    assert second["output_state"] == "unconsumed"
    (capture,) = _readme_python("### Capture a local edit", "### Combine two edits")
    workspace_id, run_id, _ = _python(project, capture).split(maxsplit=2)
    assert workspace_id == first["workspace_id"] == second["workspace_id"]
    _click("run", "select", run_id)
    latest = reviewed.replace("A second note", "A third note")
    driver.write_text(latest)
    with sp.open(project, backend="copy") as ws, pytest.raises(ValueError, match="conflicts with selected"):
        ws.edit("demo.py", sp.FROM_CHECKOUT)
    diagnostic = _push(project, preview=True, refuse=True)
    assert "demo.py" in diagnostic
    assert driver.read_text() == latest
    saved = tmp_path / "saved.py"
    shutil.copyfile(driver, saved)
    with sp.open(project, activate=False) as view:
        assert view.ref.id == workspace_id
        chosen = view.runs[run_id]
        assert chosen.output_state == "selected"
        assert chosen.read_text("demo.py") == reviewed
    driver.write_text(reviewed)
    _push(project, preview=True)
    _push(project)
    shutil.copyfile(saved, driver)
    with sp.open(project, backend="copy") as ws:
        assert ws.ref.id == workspace_id
        updated = ws.edit("demo.py", sp.FROM_CHECKOUT)
        assert updated.read_text("demo.py") == latest
        updated.select()
    _push(project)
    assert "Materialized 0 operations" in _push(project)
    assert driver.read_text() == latest
    assert not (project / "SHEPHERD_QUICKSTART.txt").exists()
