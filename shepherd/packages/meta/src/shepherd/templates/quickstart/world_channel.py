"""Propose a note and inspect it before deciding whether to keep it.

Save this file as demo.py in a fresh project, then run

    shepherd init
    shepherd doctor
    python demo.py

Edit TEXT to try a second proposal. Selection updates the managed workspace.
Use vcs-core push --dry-run to preview a separate local checkout update.
"""

import json
import sys

import shepherd as sp

TEXT = "Hello from a Shepherd retained output.\n"
PATH = "SHEPHERD_QUICKSTART.txt"


def main() -> None:
    """Leave a reviewable proposal in the workspace."""
    with sp.open(".") as workspace:
        run = workspace.propose(repo=workspace.git_repo(), path=PATH, text=TEXT)
        output = run.output()
        summary = {
            "run_ref": run.run_ref,
            "status": run.status,
            "output_state": output.state,
            "changed_paths": list(output.changed_paths),
            "preview": output.read_text(PATH),
            "inspect": f"shepherd run changeset {run.run_ref} --read {PATH}",
            "keep": f"shepherd run select {run.run_ref}",
            "discard": f"shepherd run discard {run.run_ref}",
        }
        sys.stdout.write(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
