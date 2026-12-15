"""Python submitted to the worker. Keep the calling script separate."""

# --8<-- [start:body]
from shepherd import May, ReadOnly, TaskRepo


def fix(docs: May[TaskRepo, ReadOnly], backend: TaskRepo, issue: str) -> None:
    title = docs.read("guide.md").decode("utf-8").strip()
    backend.write("candidate.py", f"{title} fix for {issue}\n".encode("utf-8"))
# --8<-- [end:body]
