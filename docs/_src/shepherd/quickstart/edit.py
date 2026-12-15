"""Use a local editing function and read the selected file."""

# --8<-- [start:edit]
import shepherd as sp


def edit(text: str) -> str:
    return text.replace("Ready for review.", "Reviewed by the team.")


with sp.open(".") as ws:
    repo = ws.git_repo()
    original = ws.read_text(repo=repo, path="NOTE.txt")
    run = ws.propose(repo=repo, path="NOTE.txt", text=edit(original))
    print(run.run_ref)
    print(run.output().read_text("NOTE.txt"), end="")
# --8<-- [end:edit]
