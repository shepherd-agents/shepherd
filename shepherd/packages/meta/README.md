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

## Managed workspaces

Check the [platform requirements](../../../docs/shepherd/roadmap.md) first.
Follow the [quickstart](../../../docs/shepherd/start/index.md#prepare-a-workspace)
to initialize a project and inspect edits before installing a Python worker.

- `sp.open(".")` opens the initialized project root. Save `ws.ref.id` with
  `run.run_ref` and compare the workspace ID before using `ws.runs[run_id]`.
- `ws.edit(path, text)` and `ws.edit(path, sp.FROM_CHECKOUT)` create a retained
  proposal without a provider or a prepared Python worker.
- Register explicit source with `workspace.tasks.register_source(...)` or
  provide a unique import path to `workspace.tasks.register(...)`.
- Start a retained run with `task.run(repo=ws.git_repo(), ...)`. Inspect
  `run.changed_paths` and `run.read_text(path)` before deciding.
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
