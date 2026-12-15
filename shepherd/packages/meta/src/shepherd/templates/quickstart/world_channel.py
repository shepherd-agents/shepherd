"""Deterministic workspace quickstart.

In a fresh project on a supported CPython 3.12 host, run

    shepherd runtime install
    shepherd init
    shepherd doctor
    python world_channel.py
    shepherd run show --latest
    shepherd run trace --latest --events
"""

from __future__ import annotations

import json
import sys

import shepherd as sp

# Submit source bytes for confined preparation; do not import the declaration in
# the host. This keeps the generated demo a standalone file. The repo annotation
# remains the whole writable grant, and the static provider supplies execution.
TASK_SOURCE = """from shepherd import GitRepo

def write_note(repo: GitRepo, topic: str, output_path: str, output_text: str) -> None:
    '''Write one quickstart note into a retained workspace output.'''
"""


def main() -> None:
    """Run a deterministic retained-output workspace demo."""
    with sp.open(".") as workspace:
        task = workspace.tasks.register_source(
            task_id="quickstart.write_note",
            module="quickstart_task",
            source_text=TASK_SOURCE,
            entrypoint="write_note",
        )
        run = workspace.run(
            task.task_id,
            repo=workspace.git_repo(),
            topic="quickstart",
            output_path="SHEPHERD_QUICKSTART.txt",
            output_text="Hello from a Shepherd retained output.\n",
            placement="advisory",
            runtime={"provider": "static"},
        )
        output = run.output()
        changeset = output.changeset()
        # This smoke lane proves retained custody without advancing the selected workspace.
        settlement = output.release()
        sys.stdout.write(
            json.dumps(
                {
                    "run_ref": run.run_ref,
                    "status": run.status,
                    "output_state": output.refresh().state,
                    "changed_paths": list(changeset.changed_paths),
                    "preview": output.read_text("SHEPHERD_QUICKSTART.txt"),
                    "settlement": settlement.settlement.action,
                    "inspect": [
                        "shepherd run list",
                        "shepherd run show --latest",
                        "shepherd run trace --latest --events",
                        "shepherd run changeset --latest",
                    ],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )


if __name__ == "__main__":
    main()
