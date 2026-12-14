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
        project = folder / "project"
        project.mkdir()

        def run(name: str, *argv: str) -> str:
            command = [Path(sys.executable).parent / name, *argv]
            return subprocess.check_output(command, cwd=project, env=env, text=True, timeout=240)

        for command in sorted(scripts):
            assert "--help" in run(command, "--help")
            assert dist.version in run(command, "--version")
        local = project / "local.py"
        local.write_text(run("shepherd", "demo", "write", "offline-task"))
        assert "retained outputs can be inspected" in run("python", "-I", "local.py")
        assert not (project / ".vcscore").exists()
        if args.prepared:
            run("shepherd", "init")
            run("shepherd", "doctor")
            json.loads(run("sp", "doctor", "--json"))
            (project / "demo.py").write_text(run("shepherd", "demo", "write", "quickstart"))
            result = json.loads(run("python", "-I", "demo.py"))
            assert result["output_state"] == "released"
            assert result["run_ref"] in run("shepherd", "run", "list", "--json")
            note = "SHEPHERD_QUICKSTART.txt"
            assert note in run("shepherd", "run", "changeset", "--latest")
            assert (
                run("shepherd", "run", "changeset", "--latest", "--read", note).strip()
                == "Hello from a Shepherd retained output."
            )
            assert not (project / note).exists()
    print(json.dumps({"version": dist.version, "prepared": args.prepared, "extras": args.extras, "status": "passed"}))


if __name__ == "__main__":
    main()
