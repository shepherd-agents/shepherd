# Shepherd examples

Start with the [installation guide](../README.md#installation) and an activated
virtual environment. Use fresh projects for this early alpha. Keep older
workspaces and their stores intact.

## Local task

[offline_task.py](quickstart/offline_task.py) runs trusted Python with your own
privileges, without a provider, workspace setup or runtime download. From the
repository root, run `python examples/quickstart/offline_task.py`.

## Prepared workspace

Follow the [quickstart](../docs/shepherd/start/index.md) on a supported
CPython 3.12 host. `shepherd runtime install` prepares the interpreter.
In a fresh project run `shepherd init` and `shepherd doctor`.

- [world_channel.py](quickstart/world_channel.py) registers explicit source.
  Its static provider writes a retained note using advisory placement. The
  script releases the output, leaving checkout files alone.
- [continue_after_apply.py](workspace-handles/continue_after_apply.py) creates
  its own temporary project. It selects one proposal, applies disjoint edits
  from another, and runs a jailed task against the combined result before
  updating the checkout.
- [Workspace handles](workspace-handles/README.md) covers choosing among
  proposals, retrying and inspecting a retained output.

## Optional live examples

[agent_task.py](quickstart/agent_task.py) and
[claude_readme.py](quickstart/claude_readme.py) can make paid requests.
Review the code and [Claude setup](../README.md#optional-claude-example)
first. `shepherd doctor claude` checks readiness locally. Adding `--probe`
makes a live request.

## Notebooks

[Visual artifact notebooks](notebooks/visual_artifact/README.md) explore
retained outputs, artifacts, traces and settlement in a checkout.
