# Tasks

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Choose the execution model that fits the work.*

## A local call

The packaged `offline-task` demo uses a decorated Python function with a
body. It returns an ordinary string. The code runs with your own privileges.
Use trusted code for this kind of call. You need neither a prepared runtime
nor provider credentials to run the demo.

## A registered task

A workspace task has a versioned declaration. Register explicit source with
`workspace.tasks.register_source(...)` or a unique import path such as
`workspace.tasks.register("my_tasks:fix")`. Use the task ID returned by
registration to start a retained run with `workspace.run(task.task_id, ...)`.

The declaration describes inputs, return type and repository
[permissions](permissions.md). The [quickstart](../start/index.md) supplies
a deterministic provider for a declaration with a docstring. The
[repository access guide](../guides/grant-repo-access.md) supplies a Python
body and requests a jail.

## Inspect the declaration

Use `shepherd task list` to find the ID. Run `shepherd task show TASK_ID`
to see the version, import path, grants and recorded contract. The task
defines work you can run repeatedly. A [run](runs.md) records one invocation.
