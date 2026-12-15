"""Propose a single file in an initialized project."""

# --8<-- [start:hero]
import shepherd as sp

with sp.open(".") as ws:
    repo = ws.git_repo()
    run = ws.propose(repo=repo, path="NOTE.txt", text="Ready for review.\n")
    print(run.run_ref)
    print(run.output().changed_paths)
    print(run.output().read_text("NOTE.txt"), end="")
# --8<-- [end:hero]
