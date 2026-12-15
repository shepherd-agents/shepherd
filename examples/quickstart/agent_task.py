"""Register a task and ask Claude to propose a program.

This makes a live request. In a fresh project on macOS ARM64 with CPython 3.12
and the signed-in Claude CLI, run

    shepherd runtime install
    shepherd init
    shepherd doctor claude
    python agent_task.py

Review the retained proposal before selecting it. Selecting advances the managed
workspace. Updating files in your checkout is a separate step.
"""

from __future__ import annotations

import shutil
import sys

import shepherd as sp

PROMPT = "a mesmerizing spinning 3D ASCII donut animation in the terminal"
TASK_ID = "quickstart.write_program"

# The submitted declaration is plain, importable source. Its signature is the permission surface:
# bare GitRepo is the writable workspace-handle grant used by the Claude provider.
WRITE_PROGRAM_SOURCE = '''
import shepherd as sp

def write_program(repo: sp.GitRepo, prompt: str, output_path: str = "program.py") -> None:
    """Write a small, self-contained Python program that does what `prompt` asks.

    Save it to output_path. It must run with plain `python3`, read no input,
    and finish on its own within about ten seconds.
    """
'''


def register_task(workspace: sp.ShepherdWorkspace) -> object:
    """Register the exact source used by the generated demo."""
    return workspace.tasks.register_source(
        task_id=TASK_ID,
        module="quickstart_agent_task",
        source_text=WRITE_PROGRAM_SOURCE,
        entrypoint="write_program",
    )


def _live_ready() -> tuple[bool, str]:
    from shepherd_dialect import claude_auth_status

    if shutil.which("claude") is None:
        return False, "`claude` is not on PATH; run `shepherd doctor claude`"
    auth = claude_auth_status()
    if not auth.ok:
        return False, auth.detail
    return True, "ready"


def main() -> None:
    """Register the task and run the live Claude retained-output demo."""
    ready, reason = _live_ready()
    if not ready:
        sys.exit(f"not ready — {reason}")

    with sp.open(".") as workspace:
        register_task(workspace)
        run = workspace.run(
            TASK_ID,
            repo=workspace.git_repo(),
            prompt=PROMPT,
            output_path="donut.py",
            placement="jail",
            runtime={"provider": "claude"},
        )
        output = run.output()
        changed = ", ".join(output.changeset().changed_paths)
        print(f"retained: {run.run_ref} wrote {changed} (nothing applied to your files)")
        print()
        print("Review the proposed program before running any generated code.")
        print(f"  shepherd run changeset {run.run_ref} --read donut.py")
        print()
        print("Choose one action after review.")
        print(f"  shepherd run select {run.run_ref}")
        print(f"  shepherd run discard {run.run_ref}")


if __name__ == "__main__":
    main()
