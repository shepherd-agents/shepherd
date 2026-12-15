"""Grant a jailed task write access to one of two disjoint project roots."""

# --8<-- [start:grants]
import shepherd as sp

with sp.open(".") as ws:
    task = ws.tasks.register_file("tasks.py", entrypoint="fix")
    run = task.run(
        bindings={
            "docs": ws.bind(root="docs", name="docs"),
            "backend": ws.bind(root="backend", name="backend"),
        },
        issue="#142",
        placement="jail",
    )
    print(run.run_ref)
    print(run.record.enforcement)
    print(run.changeset(name="backend").changed_paths)
    output = run.output()
    print(output.read_text("backend/candidate.py"), end="")
# --8<-- [end:grants]
