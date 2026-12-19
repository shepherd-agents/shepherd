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

Use a CPython 3.11–3.14 client and Git on a [supported host](../roadmap.md).
The local example runs trusted code with your own privileges. Follow the
[workspace steps](index.md#prepare-a-workspace) to retain and review a proposal.
Only managed Python tasks require a separate worker.
