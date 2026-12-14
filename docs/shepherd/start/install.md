# Install

> Page status: fast-follow
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py

*Quickstart. Choose a Python environment for Shepherd.*

Install `shepherd-ai` in a virtual environment. The import name is `shepherd`.

```bash
python -m pip install shepherd-ai
shepherd demo write offline-task > local.py
python local.py
```

Use CPython 3.11–3.14 for local tasks. For prepared work, use CPython 3.12
on a supported [ARM64 host](../roadmap.md). Follow the
[prepared workspace steps](index.md#prepare-a-workspace) in a fresh project
before registering a task.
