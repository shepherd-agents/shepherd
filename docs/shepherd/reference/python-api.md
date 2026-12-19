# Python API

> Page status: scaffold
> Source state: generated
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: scripts/gen_shepherd_api_inventory.py --check

*Reference. Exact, generated facts. The mental model lives in concepts, recipes in guides.*

!!! warning "Early API"
    This is the entry page for the Python API reference. The per-symbol pages
    under `reference/api/` come straight from the public facade docstrings. The
    API is still taking shape — expect names and signatures to change before a
    stable release.

Use `import shepherd as sp` and [`sp.open`](api/open.md) to work with a
managed project. Declare instructions with [`sp.agent`](api/agent.md) or
[`sp.AgentSpec`](api/AgentSpec.md). Use [`sp.TaskRepo`](api/TaskRepo.md)
inside a Python worker and [`sp.GitRepo`](api/GitRepo.md) in your application.

See [Tasks](../concepts/tasks.md) for examples. The per-symbol pages cover
the public imports. Some of these resolve at runtime and have only a source
reference in the generated inventory.
