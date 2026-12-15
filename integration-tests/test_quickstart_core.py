"""Core evidence for the v0.1.2 getting-started quickstart."""

from __future__ import annotations

import hashlib
import importlib.resources
import json
import runpy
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
        assert not (root / ".vcscore/prepared-runtime").exists()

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
    """The deterministic world-channel quickstart runs from `sp init`."""
    root = tmp_path / "workspace"
    root.mkdir()
    init_result = CliRunner().invoke(shepherd_cli, ["init", str(root)])
    assert init_result.exit_code == 0, init_result.output

    def inventory() -> dict[str, str]:
        # The separate activation check may refresh the existing session owner record.
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file() and path != root / ".vcscore/session.lock"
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
        [sys.executable, str(QUICKSTART_EXAMPLES / "world_channel.py")],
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
    assert not (root / ".vcscore/prepared-runtime").exists()

    show = CliRunner().invoke(shepherd_cli, ["run", "show", "--latest", "--json"])
    assert show.exit_code == 0, show.output
    assert json.loads(show.output)["run_ref"] == summary["run_ref"]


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
