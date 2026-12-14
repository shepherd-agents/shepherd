# Shepherd Python API

This directory contains the `shepherd` import package and the `shepherd` and
`sp` commands. Install the bundled distribution in a fresh virtual environment.

```bash
python -m pip install shepherd-ai
shepherd demo write offline-task > local.py
python local.py
```

A local task runs trusted Python with your privileges. It needs no provider
credentials or managed workspace. This early alpha requires fresh projects.
Preserve older workspace stores and ordinary files separately.

## Prepared workspaces

Check the [platform requirements](../../../docs/shepherd/roadmap.md) first.
On a supported CPython 3.12 host, follow the
[prepared quickstart](../../../docs/shepherd/start/index.md#prepare-a-workspace)
to install the interpreter, initialize a project and check readiness.

- `sp.open(".")` opens an initialized workspace.
- Register explicit source with `workspace.tasks.register_source(...)` or
  provide a unique import path to `workspace.tasks.register(...)`.
- Start a retained run with `workspace.run(task.task_id, ...)`. Inspect
  `run.output()` and its changeset before settling the whole proposal.
- [Select, apply, release or discard](../../../docs/shepherd/concepts/runs.md)
  once. Selection and application advance the managed workspace. Use
  `vcs-core push --dry-run` to preview a separate checkout update.

See the [examples](../../../examples/README.md) for the deterministic static
provider, a jailed Python task and the optional Claude workflow.

## Development

From the repository root:

```bash
uv sync --all-packages
uv run pytest shepherd/packages/meta/tests
```

## License

MIT
