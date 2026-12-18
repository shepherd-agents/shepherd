# Shepherd examples

Start with the [installation guide](../README.md#installation) and an activated
virtual environment. Use fresh projects for this early alpha. Keep older
workspaces and their stores intact.

## Local task

[offline_task.py](quickstart/offline_task.py) runs trusted Python with your own
privileges, without a provider, workspace setup or runtime download. From the
repository root, run `python examples/quickstart/offline_task.py`.

## Managed workspace

Follow the [quickstart](../docs/shepherd/start/index.md) with Git and CPython
3.11 through 3.14. Save the first script in a fresh project before running
`shepherd init` and `shepherd doctor`.

- [world_channel.py](quickstart/world_channel.py) uses `ws.edit` and leaves a
  note pending. Save both printed IDs to review the same run on restart.
- [continue_after_apply.py](workspace-handles/continue_after_apply.py) creates
  its own temporary project. It selects one proposal, applies disjoint edits
  from another, then continues in a fresh process before writing the checkout.
  Use `--prepared` after installing the optional worker to exercise jailed tasks.
- [Workspace handles](workspace-handles/README.md) covers choosing among
  proposals, retrying and inspecting a retained output.

## Optional live examples

[agent_task.py](quickstart/agent_task.py) and
[claude_readme.py](quickstart/claude_readme.py) can make paid requests.
Review the code and [Claude setup](../README.md#delegate-to-claude)
first. `shepherd doctor claude` checks readiness locally. Adding `--probe`
makes a live request.

## Notebooks

[Visual artifact notebooks](notebooks/visual_artifact/README.md) explore
retained outputs, artifacts, traces and settlement in a checkout.
