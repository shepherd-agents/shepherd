"""Ask Claude to propose an edit to README.md.

This makes a live request. Start with a fresh project containing README.md.
On macOS ARM64 with CPython 3.12 and the signed-in Claude CLI, run

    shepherd init
    shepherd doctor claude
    python claude_readme.py
"""

from __future__ import annotations

import json
import shutil
import sys

import shepherd as sp


@sp.agent
def update_readme(repo: sp.GitRepo, goal: str, output_path: str = "README.md") -> None:
    """Use Claude to make the README clearer for a first-time developer.

    Keep the edit small. Preserve existing factual claims. Write the proposed
    README to output_path inside the retained workspace output.
    """


def register_task(workspace: sp.ShepherdWorkspace) -> sp.WorkspaceTask:
    """Register the declaration without invoking the provider."""
    return workspace.tasks.register(update_readme)


def _live_ready() -> tuple[bool, str]:
    from shepherd_dialect import claude_auth_status

    if shutil.which("claude") is None:
        return False, "`claude` is not on PATH"
    auth = claude_auth_status()
    if not auth.ok:
        return False, auth.detail
    try:
        from shepherd_dialect import native_jail_available
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        return False, f"could not check native jail: {exc}"
    if not native_jail_available():
        return False, "native jail is unavailable"
    return True, "ready"


def main() -> None:
    """Run the optional live Claude retained-output demo."""
    ready, reason = _live_ready()
    if not ready:
        sys.stdout.write(json.dumps({"skipped": True, "reason": reason}, indent=2, sort_keys=True) + "\n")
        return

    with sp.open(".") as workspace:
        task = register_task(workspace)
        run = task.run(
            repo=workspace.git_repo(),
            goal="tighten the quickstart section",
            placement="jail",
            runtime={"provider": "claude"},
        )
        sys.stdout.write(
            json.dumps(
                {
                    "workspace_id": workspace.ref.id,
                    "workspace_path": str(workspace.workspace_path),
                    "run_ref": run.run_ref,
                    "status": run.status,
                    "changed_paths": list(run.changed_paths),
                    "state": run.output_state,
                    "next": [
                        f"shepherd run changeset {run.run_ref}",
                        f"shepherd run select {run.run_ref}",
                    ],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


if __name__ == "__main__":
    main()
