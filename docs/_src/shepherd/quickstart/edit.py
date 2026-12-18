"""Use a local editing function and read the selected file."""

# --8<-- [start:edit]
import shepherd as sp


def edit(text: str) -> str:
    return text.replace("Ready for review.", "Reviewed by the team.")


with sp.open(".") as ws:
    repo = ws.git_repo()
    original = ws.read_text("NOTE.txt", repo=repo)
    run = ws.edit("NOTE.txt", edit(original), repo=repo)
    print(run.run_ref)
    print(run.read_text("NOTE.txt"), end="")
# --8<-- [end:edit]
