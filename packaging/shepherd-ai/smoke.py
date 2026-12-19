"""Check installed commands and optional prepared execution from outside a checkout."""

# ruff: noqa: INP001
from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import tempfile
from importlib import metadata, util
from pathlib import Path


def main() -> None:
    """Verify installation, discovery and the documented starts without provider calls."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepared", action="store_true")
    parser.add_argument("--help-fixture", type=Path)
    parser.add_argument("--extras", action="store_true")
    args = parser.parse_args()
    if not __debug__ or not sys.flags.isolated or sys.prefix == sys.base_prefix:
        raise SystemExit("Use an isolated virtual environment and python -I without -O")
    root = Path(sys.prefix).resolve()
    if {"PYTHONPATH", "PYTHONHOME", "VCS_CORE_NESTED_OPERATIONS"} & os.environ.keys():
        raise SystemExit("Unset import path overrides and experimental flags")
    from shepherd_core.package import discover_packages

    import shepherd

    dist = metadata.distribution("shepherd-ai")
    assert dist.version == shepherd.__version__
    for name in (
        "shepherd",
        "shepherd_core",
        "shepherd_runtime",
        "shepherd_dialect",
        "shepherd2",
        "commons_vcs",
        "shepherd_contexts",
        "shepherd_providers",
        "shepherd_export",
        "shepherd_kernel_v3_reference",
        "vcs_core",
    ):
        spec = util.find_spec(name)
        assert spec is not None
        assert spec.origin is not None
        assert Path(spec.origin).resolve().is_relative_to(root), name
    assert util.find_spec("shepherd_transform") is None
    assert util.find_spec("shepherd_citation_checker") is None
    assert "citation_checker" not in discover_packages()
    assert not any(e.name == "shepherd-check-citations" for e in metadata.entry_points(group="console_scripts"))
    scripts = {e.name for e in dist.entry_points if e.group == "console_scripts"}
    assert scripts == {"shepherd", "sp", "vcs-core"}
    for group, name in (
        ("shepherd.providers", "claude"),
        ("shepherd.contexts", "workspace"),
        ("vcscore.substrate_plugins", "shepherd.run_driver"),
    ):
        (plugin,) = (e for e in dist.entry_points if e.group == group and e.name == name)
        assert plugin.load()
    if args.extras:
        for extra in ("claude_agent_sdk", "openai"):
            importlib.import_module(extra)

    with tempfile.TemporaryDirectory(prefix="installed-consumer-") as directory:
        folder = Path(directory).resolve()
        env = os.environ.copy()
        env["GIT_CEILING_DIRECTORIES"] = str(folder)
        env["VCS_CORE_CACHE_HOME"] = str(folder / "cache")
        env["VCS_CORE_HOME"] = str(folder / "data")
        project = folder / "project"
        project.mkdir()
        if args.prepared and sys.platform == "darwin":
            user = folder / "standalone-user"
            user.mkdir(mode=0o700)
            standalone = dict(env, HOME=str(user))
            standalone.pop("VCS_CORE_HOME")
            result = subprocess.run(
                [Path(sys.executable).parent / "shepherd", "doctor", "--json"],
                cwd=project,
                env=standalone,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            assert result.returncode == 1, result.stderr  # The project still needs setup.
            checks = json.loads(result.stdout)["checks"]
            guard = next(item for item in checks if item["name"] == "private-storage-read-guard")
            assert guard["status"] == "passed", guard
            assert guard["required"] is False
            assert not (user / ".vcs-core").exists()

        def run(name: str, *argv: str) -> str:
            command = [Path(sys.executable).parent / name, *argv]
            return subprocess.check_output(command, cwd=project, env=env, text=True, timeout=240)

        if args.help_fixture:
            env.update(COLUMNS="80", NO_COLOR="1")
            commands = json.loads(args.help_fixture.read_text())["commands"]
            assert commands
            for entry in commands:
                program, *arguments = entry["name"].split()
                assert program in scripts
                assert run(program, *arguments, "--help").rstrip() == entry["help"], entry["name"]
        for command in sorted(scripts):
            assert "--help" in run(command, "--help")
            assert dist.version in run(command, "--version")
        local = project / "local.py"
        local.write_text(run("shepherd", "demo", "write", "offline-task"))
        assert "retained outputs can be inspected" in run("python", "-I", "local.py")
        assert not (project / ".vcscore").exists()
        # A first proposal must work with an empty interpreter cache and no account.
        env["SHEPHERD_INTERPRETER_LAYERS"] = str(folder / "absent")
        demo = project / "demo.py"
        demo.write_text(run("shepherd", "demo", "write", "quickstart"))
        tasks = project / "tasks.py"
        tasks.write_text(
            "import shepherd as sp\n"
            "def check(repo: sp.TaskRepo) -> None:\n"
            "    import sys\n"
            "    assert sys.version_info[:3] == (3, 12, 13)\n"
            "    repo.write('seen.txt', repo.read('SHEPHERD_QUICKSTART.txt'))\n"
        )
        declaration = project / "review.py"
        declaration.write_text(
            """import shepherd as sp
@sp.agent
def review(repo: sp.May[sp.GitRepo, sp.ReadOnly], goal: str = "Review.") -> None:
    'Read the project and summarize concerns.'
    ...

@sp.task
def local_task(value: str) -> str:
    return value

with sp.open(".") as ws:
    assert ws.tasks.register(review).task_ref == "review@v1"
    assert ws.tasks.register(review).task_ref == "review@v1"
    try:
        ws.tasks.register(local_task)
    except RuntimeError as exc:
        assert "@sp.agent" in str(exc) and "register_file" in str(exc)
    else:
        raise AssertionError("trusted local task accepted as an agent")
"""
        )
        run("shepherd", "init")
        report = json.loads(run("sp", "doctor", "--json"))
        assert report["ok"]
        assert report["workflow"] == "portable-quickstart"
        result = json.loads(run("python", "demo.py"))
        assert result["output_state"] == "unconsumed"
        assert Path(result["workspace_path"]).samefile(project)
        info = json.loads(run("shepherd", "workspace", "info", result["workspace_id"], "--json"))
        store = Path(info["store_path"])
        assert store.is_relative_to(folder / "data")
        assert result["run_ref"] in info["pending_runs"]
        assert not (project / ".vcscore").exists()
        run("python", "-I", "review.py")
        assert result["run_ref"] in run("shepherd", "run", "list", "--json")
        note = "SHEPHERD_QUICKSTART.txt"
        assert note in run("shepherd", "run", "changeset", "--latest")
        assert run("shepherd", "run", "changeset", "--latest", "--read", note).strip() == result["preview"].strip()
        run("shepherd", "run", "select", result["run_ref"])
        run("vcs-core", "push", "--dry-run")
        assert not (project / note).exists()
        run("vcs-core", "push")
        assert (project / note).read_bytes() == result["preview"].encode()
        demo.write_text(demo.read_text().replace("Hello from", "Another note from"))
        tasks.write_text(tasks.read_text() + "# local revision\n")
        (project / "local.txt").write_bytes(b"new local file\r\n")
        revised = json.loads(run("python", "demo.py"))
        assert revised["run_ref"] != result["run_ref"]
        assert revised["preview"].startswith("Another note from")
        run("shepherd", "run", "discard", revised["run_ref"])
        run(
            "python",
            "-I",
            "-c",
            """import shepherd as sp
with sp.open(".") as ws:
    for path in ("demo.py", "tasks.py", "local.txt"):
        run = ws.edit(path, sp.FROM_CHECKOUT)
        assert run.changed_paths == (path,)
        run.select()
    assert ws.read_text("local.txt") == "new local file\\r\\n"
    assert ws.tasks.get("_shepherd_propose").version == "v1"
""",
        )
        local_file = project / "local.txt"
        local_file.unlink()
        stopped = subprocess.run(
            [Path(sys.executable).parent / "vcs-core", "push"],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        assert stopped.returncode
        assert "local.txt" in stopped.stdout + stopped.stderr
        assert "Traceback" not in stopped.stdout + stopped.stderr
        assert not local_file.exists()
        local_file.write_bytes(b"new local file\r\n")
        run("vcs-core", "push")
        assert "Materialized 0 operations." in run("vcs-core", "push")
        assert not (folder / "absent").exists()
        assert not (store / "prepared-runtime").exists()
        if args.prepared:
            if "SHEPHERD_INTERPRETER_LAYERS" in os.environ:
                env["SHEPHERD_INTERPRETER_LAYERS"] = os.environ["SHEPHERD_INTERPRETER_LAYERS"]
            else:
                del env["SHEPHERD_INTERPRETER_LAYERS"]
            run("shepherd", "doctor", "python")
            run(
                "python",
                "-I",
                "-c",
                """import shepherd as sp
with sp.open(".") as ws:
    task = ws.tasks.register_file("tasks.py", entrypoint="check")
    run = task.run(repo=ws.git_repo())
    assert run.record.enforcement == "jail"
    assert run.read_text("seen.txt") == ws.read_text("SHEPHERD_QUICKSTART.txt")
    run.discard()
""",
            )
    print(json.dumps({"version": dist.version, "prepared": args.prepared, "extras": args.extras, "status": "passed"}))


if __name__ == "__main__":
    main()
