# Tasks

> Page status: release-ready
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py

*Concept. Decide who supplies the work and what access they need.*

If you already have the new text, [propose it directly](../start/index.md#bring-your-own-editor)
with `ws.edit(path, text)`. For an agent or executable Python, register the task
once and use the returned handle to start a run. Every run gets its own
ID and review decision.

## Declare instructions

Save this as `declare.py` in a new project with a `README.md`. Run
`shepherd init` and `python declare.py`.

```python title="declare.py"
--8<-- "quickstart/instructions.py:declare"
```

The script prints `improve_readme@v1`. It needs no credentials or worker.
Inspect the declaration with `shepherd task show improve_readme@v1`.
The docstring supplies instructions. The [signature](permissions.md) grants
read-write access to the repository and accepts a string goal.

Use `@sp.agent` on a trusted function with a docstring and optional
`...`. Python can execute module-level statements when you import a file.
Never import generated or untrusted code to extract instructions.
If source is unavailable, for instance in a notebook, construct the same
declaration as data.

```python
--8<-- "quickstart/declaration_data.py:data"
```

## Delegate to Claude

On a [supported Mac](../roadmap.md#host-requirements) with CPython 3.12,
install the Claude CLI, sign in and check `shepherd doctor claude` inside the project. Review the
files and access you grant. Running this next block sends a **live request**
that can incur costs. Only run it with a project you are willing to share
with the provider. A separate Python worker is unnecessary.

```python
import shepherd as sp

with sp.open(".") as ws:
    task = ws.tasks.task("improve_readme@v1")
    run = task.run(
        repo=ws.git_repo(),
        goal="Explain the offline demo",
        runtime={"provider": "claude"},
    )
    print(ws.ref.id, run.run_ref, run.changed_paths)
    print(run.read_text("README.md"))
```

Use the run ID to [inspect the proposal](runs.md#inspect-a-run).
The managed Claude route requires one repository and an explicit
provider. Unsupported configurations fail before the provider starts.

## Run Python in a worker

Put the function body in its own Python file, such as `tasks.py`.
When that module resolves to one source file, use
`task = ws.tasks.register("tasks:fix")`. With isolated Python or an
ambiguous module name, use `ws.tasks.register_file("tasks.py", entrypoint="fix")`.
For generated source, use `ws.tasks.register_source` with `task_id`,
`module`, `entrypoint` and `source_text`.

Shepherd captures a single source file. It loads submitted code in the
confined worker, so keep the calling script separate. Omit provider
options when running the body. See the [two-directory example](../guides/grant-repo-access.md)
for setup, accepted imports and the task's file interface.

## Update a definition

Registering the same active definition again returns its exact handle.
Changing a goal at run time does not create a new task version. A change to
the declaration or implementation requires an explicit update. For example,
after editing the instructions in `declare.py`, replace the registration line
with `task = ws.tasks.update("improve_readme", improve_readme, base_version="v1")`.
Use the version you actually reviewed. If it is stale, inspect the current
definition before updating.

`task.task_ref` gives the exact reference, and `task.definition` gives its
recorded definition. An existing v1 handle still names v1 after an update.
On reopening, use `ws.tasks.task("improve_readme@v1")` for that version or
`ws.tasks.task("improve_readme")` to follow the active version. Switching
between instructions and an executable body requires a new name.

## Run trusted Python locally

The `offline-task` demo uses `@sp.task` to invoke a local function with
your own privileges. Try it in an ordinary directory outside a managed project.

```bash
shepherd demo write offline-task > local.py
python local.py
```

This returns a string directly. For a retained workspace proposal, use one
of the [managed operations](../start/index.md).
