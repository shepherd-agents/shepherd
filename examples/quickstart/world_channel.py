"""Propose a note and inspect it before deciding whether to keep it.

Save this file as demo.py in a fresh project, then run

    shepherd init
    shepherd doctor
    python demo.py

Edit TEXT to try a second proposal. Each edit replaces one non-executable
regular file in an existing directory with up to 1 MiB of UTF-8 text.
Deletion and changes to file permissions are outside this editor.

Review the printed run snapshot before choosing keep or discard. After
selection the run status remains retained and the output state is selected.
Use vcs-core push --dry-run to preview a separate local checkout update.
"""

import json
import sys

import shepherd as sp

TEXT = "Hello from a Shepherd retained output.\n"
PATH = "SHEPHERD_QUICKSTART.txt"


def main() -> None:
    """Leave a reviewable proposal in the workspace."""
    with sp.open(".") as ws:
        run = ws.edit(PATH, TEXT)
        summary = {
            "workspace_id": ws.ref.id,
            "workspace_path": str(ws.workspace_path),
            "run_ref": run.run_ref,
            "status": run.status,
            "output_state": run.output_state,
            "changed_paths": list(run.changed_paths),
            "preview": run.read_text(PATH),
            "inspect": f"shepherd run changeset {run.run_ref} --read {PATH}",
            "keep": f"shepherd run select {run.run_ref}",
            "discard": f"shepherd run discard {run.run_ref}",
        }
        sys.stdout.write(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
