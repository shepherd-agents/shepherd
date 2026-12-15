"""Declare an agent without launching it."""

# --8<-- [start:declare]
import shepherd as sp


@sp.agent
def improve_readme(repo: sp.GitRepo, goal: str) -> None:
    """Improve README.md to meet the goal. Preserve existing facts."""
    ...


with sp.open(".") as ws:
    task = ws.tasks.register(improve_readme)
    print(task.task_ref)
# --8<-- [end:declare]
