"""Propose a single file in an initialized project."""

# --8<-- [start:hero]
import shepherd as sp

with sp.open(".") as ws:
    run = ws.edit("NOTE.txt", "Ready for review.\n")
    print(ws.ref.id, ws.workspace_path)
    print(run.run_ref)
    print(run.changed_paths)
    print(run.read_text("NOTE.txt"), end="")
# --8<-- [end:hero]
