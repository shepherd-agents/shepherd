"""Declare exactly the same instructions from data in a notebook."""

# --8<-- [start:data]
import shepherd as sp

improve_readme = sp.AgentSpec(
    name="improve_readme",
    instructions="Improve README.md to meet the goal. Preserve existing facts.",
    parameters={"repo": sp.GitRepo, "goal": str},
)

with sp.open(".") as ws:
    task = ws.tasks.register(improve_readme)
    print(task.task_ref)
# --8<-- [end:data]
