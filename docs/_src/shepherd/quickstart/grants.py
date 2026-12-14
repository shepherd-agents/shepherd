"""Grant a jailed task write access to one of two disjoint project roots."""

# --8<-- [start:grants]
import shepherd as sp

source = """from shepherd import GitRepo, May, ReadOnly

def fix(docs: May[GitRepo, ReadOnly], backend: GitRepo, issue: str) -> None:
    backend.write("candidate.py", f"# fix for {issue}".encode())
"""

with sp.open(".") as workspace:
    task = workspace.tasks.register_source(
        task_id="docs.fix",
        module="docs_fix",
        source_text=source,
        entrypoint="fix",
    )
    run = workspace.run(
        task.task_id,
        bindings={
            "docs": workspace.bind(root="docs/", name="docs"),
            "backend": workspace.bind(root="backend/", name="backend"),
        },
        issue="#142",
        placement="jail",
    )
    print(run.record.enforcement)
    print(run.changeset(name="backend").changed_paths)
    output = run.output()
    print(output.read_text("backend/candidate.py"))
    output.select()
# --8<-- [end:grants]
