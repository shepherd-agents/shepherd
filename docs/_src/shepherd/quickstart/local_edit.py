"""Bring a deliberate edit to the driver into the same review flow."""

# --8<-- [start:local]
import shepherd as sp

with sp.open(".") as ws:
    run = ws.propose_local(repo=ws.git_repo(), path="demo.py")
    print(run.run_ref)
    print(run.output().changed_paths)
# --8<-- [end:local]
