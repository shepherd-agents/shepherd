"""Reopen an exact run in the verified workspace."""

# --8<-- [start:reopen]
import sys

import shepherd as sp

workspace_id, run_id = sys.argv[1:]
with sp.open(".", activate=False) as ws:
    if ws.ref.id != workspace_id:
        raise ValueError("Open the original workspace")
    run = ws.runs[run_id]
    print(run.status, run.output_state)
    print(run.read_text("NOTE.txt"), end="")
# --8<-- [end:reopen]
