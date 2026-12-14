# Shepherd Examples

For Shepherd 0.4.0 start with the [public examples](../../examples/README.md)
or the [quickstart](../../docs/shepherd/start/index.md). This directory keeps
earlier examples for contributors porting workflows. Legacy task class
reconstruction is disabled. Some examples use older imports or require a live
provider.

## Tutorials

| File | Description |
|------|-------------|
| `tutorials/syntax_nucleus.py` | Function-form `@task`, `workspace`, `deliver`, and `Run` |
| `tutorials/01_simple.py` | Basic task definition, execution, outputs, and effects |
| `tutorials/02_contexts.py` | Contexts, scopes, binding styles, and session state |
| `tutorials/03_steps.py` | Multi-step tasks with `@step` |
| `tutorials/04_workspaces.py` | Git-backed workspaces and isolation patterns |
| `tutorials/05_artifacts.py` | File artifacts from task execution |
| `tutorials/06_debugging.py` | Debugging tools and troubleshooting |
| `tutorials/07_devices.py` | Devices, fluent `Pipeline`, and error handling |

See [tutorials/README.md](tutorials/README.md) for the full tutorial inventory.

## Historical scenarios

| File | Status | Description |
|------|--------|-------------|
| `scenarios/simple_tasks.py` | legacy-class-form | Basic task patterns without dependencies |
| `scenarios/fix_bug.py` | legacy-class-form | Writable bug-fix demonstration |
| `scenarios/review_code.py` | legacy-class-form | Read-only code review demonstration |
| `scenarios/readonly_analysis.py` | legacy-class-form | Read-only codebase analysis |
| `scenarios/combined_chaining.py` | legacy-class-form | Advanced continuity across chained tasks |

See [scenarios/README.md](scenarios/README.md) for migration context.

## Utilities

`utils.py` contains helper functions for examples, such as temporary git
workspace setup and formatted output. It is not part of the public API.
