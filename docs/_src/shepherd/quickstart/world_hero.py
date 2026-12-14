"""A retained note in a fresh, initialized workspace with a prepared interpreter."""

# --8<-- [start:hero]
import shepherd as sp

source = """from shepherd import GitRepo

def write_note(repo: GitRepo, topic: str, output_path: str, output_text: str) -> None:
    '''Write one note about the requested topic.'''
"""

with sp.open(".") as workspace:
    task = workspace.tasks.register_source(
        task_id="docs.note",
        module="docs_note",
        source_text=source,
        entrypoint="write_note",
    )
    run = workspace.run(
        task.task_id,
        repo=workspace.git_repo(),
        topic="shepherd",
        output_path="NOTE.txt",
        output_text="Hello from a Shepherd retained output.\n",
        placement="advisory",
        runtime={"provider": "static"},
    )
    output = run.output()
    print(list(output.changeset().changed_paths))
    print(output.read_text("NOTE.txt"), end="")
    output.release()
# --8<-- [end:hero]
