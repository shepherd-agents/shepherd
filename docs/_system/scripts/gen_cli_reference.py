"""Capture installed CLI help and render the public command reference."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from _facade import PRODUCT_VERSION, PROTO_ROOT

FIXTURE = PROTO_ROOT / "docs/_generated/shepherd/cli-help.json"
PAGE = PROTO_ROOT / "docs/shepherd/reference/cli.md"
COMMANDS = (
    "shepherd",
    "shepherd demo",
    "shepherd demo write",
    "shepherd runtime",
    "shepherd runtime install",
    "shepherd init",
    "shepherd workspace",
    "shepherd workspace list",
    "shepherd workspace info",
    "shepherd workspace restore",
    "shepherd workspace delete",
    "shepherd doctor",
    "shepherd doctor python",
    "shepherd doctor claude",
    "shepherd task",
    "shepherd task list",
    "shepherd task register",
    "shepherd task show",
    "shepherd run",
    "shepherd run list",
    "shepherd run show",
    "shepherd run trace",
    "shepherd run outputs",
    "shepherd run changeset",
    "shepherd run select",
    "shepherd run apply",
    "shepherd run release",
    "shepherd run discard",
    "shepherd run repair",
    "vcs-core init",
    "vcs-core status",
    "vcs-core push",
    "vcs-core recover-materialization",
    "shepherd package",
)

HEAD = f"""# CLI

> Page status: release-ready
> Source state: checked-fixture
> Applies to: Shepherd v{PRODUCT_VERSION}
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/gen_cli_reference.py --check

*Reference. These help blocks come from installed commands.*

Start with the [quickstart](../start/index.md). Use `shepherd run list --json`
to find a full run ID. You can inspect the latest changeset with `--latest`.
Use the exact ID for a decision. Only one decision can consume an output.

Use `shepherd workspace list` from any directory to find the workspace ID.
Inspect `shepherd workspace info WORKSPACE_ID` before trying to restore a
[lost checkout](../concepts/runs.md#restore-a-lost-checkout).

[Selecting or applying](../concepts/runs.md) advances the managed workspace.
To update your checkout, first preview the effect with `vcs-core push --dry-run`.
"""


def capture(python: Path) -> str:
    """Run the installed entry points in a clean directory."""
    commands = []
    with tempfile.TemporaryDirectory(prefix="shepherd-help-") as root:
        for name in COMMANDS:
            program, *args = name.split()
            result = subprocess.run(
                [python.parent / program, *args, "--help"],
                cwd=root,
                env={**os.environ, "COLUMNS": "80", "NO_COLOR": "1"},
                capture_output=True,
                text=True,
                check=True,
            )
            commands.append({"name": name, "help": result.stdout.rstrip()})
    return json.dumps({"commands": commands}, indent=2, ensure_ascii=False) + "\n"


def render(fixture: str) -> str:
    """Render the ordered, reviewed help selection verbatim."""
    parts = [HEAD]
    commands = json.loads(fixture)["commands"]
    if tuple(cmd["name"] for cmd in commands) != COMMANDS:
        raise ValueError("CLI list changed. Recapture the installed help with --capture.")
    for cmd in commands:
        parts.append(f"\n## `{cmd['name']}`\n\n```text\n{cmd['help']}\n```\n")
    return "".join(parts)


def main() -> int:
    """Refresh the page, capture an installation or check for drift."""
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check the fixture and rendered page.")
    mode.add_argument("--capture", action="store_true", help="Refresh the fixture from the installed bundle.")
    options = parser.parse_args()
    installed = os.environ.get("SHEPHERD_DOCS_PYTHON")
    if options.capture:
        FIXTURE.write_text(capture(Path(installed or sys.executable).absolute()), encoding="utf-8", newline="\n")
    fixture = FIXTURE.read_text(encoding="utf-8")
    content = render(fixture)
    if options.check:
        if installed and fixture != capture(Path(installed).absolute()):
            sys.stderr.write(
                "DRIFT: CLI help differs from the installed bundle. Review and recapture with --capture.\n"
            )
            return 1
        if not PAGE.exists() or PAGE.read_text(encoding="utf-8") != content:
            sys.stderr.write("DRIFT: run python docs/_system/run.py check --regen\n")
            return 1
        sys.stdout.write("ok: cli.md matches the fixture\n")
        return 0
    PAGE.write_text(content, encoding="utf-8", newline="\n")
    sys.stdout.write(f"wrote {PAGE}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
