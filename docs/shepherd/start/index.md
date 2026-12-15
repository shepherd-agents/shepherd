# Getting started

> Page status: release-ready
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py

*Quickstart. Run a local task, then inspect a retained proposal in a prepared workspace.*

**Early alpha.** Start with a fresh directory. Keep older stores and ordinary
files intact. There is no migration path between these versions. Check the
[host requirements](../roadmap.md) before preparing a workspace.

## Run a local task

Activate a virtual environment with CPython 3.11–3.14. Choose CPython 3.12
if you plan to continue to prepared tasks.

```bash
python -m pip install shepherd-ai
shepherd demo write offline-task > local.py
python local.py
```

```text
world channel: retained outputs can be inspected before settlement
```

This is trusted Python running with your own privileges. It needs no provider
credentials, initialized project or prepared runtime.

## Prepare a workspace

Use CPython 3.12 on ARM64 macOS with Seatbelt or ARM64 Linux with Landlock
ABI 7 or later (introduced in upstream Linux 6.15). Run Linux tasks
unprivileged with no active capabilities. Choose a fresh directory.
Shepherd adopts regular files, including executables. Keep symbolic links
and Git submodules outside the files you adopt. Git-ignored untracked files
are excluded.

```bash
mkdir shepherd-demo && cd shepherd-demo
shepherd runtime install
shepherd init
shepherd doctor
```

The installer downloads and verifies a pinned interpreter. For offline setup
use `shepherd runtime install --archive PATH` with the matching archive.
The readiness check assembles a scratch runtime and tests confined imports.
Check `shepherd doctor --json` for failing or untested steps before continuing.

## Inspect a proposed edit

Save this script as `hero.py` in the initialized directory and run `python hero.py`.

```python
--8<-- "quickstart/world_hero.py:hero"
```

```text
['NOTE.txt']
Hello from a Shepherd retained output.
```

`register_source` submits the declaration for preparation. `workspace.run`
uses the registered task ID. The static provider writes the supplied text in
a retained output without a live request. This example uses advisory
[placement](../concepts/placements.md). It does not test OS write restrictions.

The script releases the output after reading it. No `NOTE.txt` appears in
the checkout. You can still inspect the retained bytes from another process.

```bash
shepherd run list
shepherd run changeset --latest
shepherd run changeset --latest --read NOTE.txt
```

The packaged variant uses a different filename. Run
`shepherd demo write quickstart > demo.py` and `python demo.py` in a fresh
prepared project, then read `SHEPHERD_QUICKSTART.txt` with the same CLI.

## Combine two edits

What if a second task has already finished by the time you accept the first
proposal? When they touch different files, you can combine their work and
give the result to a third task.

After [preparing the runtime](#prepare-a-workspace), save the
[continuation script](https://github.com/shepherd-agents/shepherd/blob/main/examples/workspace-handles/continue_after_apply.py)
as `continue_after_apply.py`. Use the same Python environment. The script
creates and removes its own temporary project. It uses jailed Python tasks
and needs no provider credentials.

```bash
python -I continue_after_apply.py
```

Follow the decisions and run IDs printed by the script. The table tracks
the new files only. The project's original `keep.txt` stays intact.

| Decision | What the next task sees | New files in the checkout |
| --- | --- | --- |
| Run two tasks on the original files | Neither proposal yet | None |
| Select the first result | `A.txt` | None |
| Apply the second result | `A.txt` and `B.txt` | None |
| Reopen the workspace, then select the third result | Both inputs and `C.txt` containing `AB` | None |
| Preview with `vcs-core push --dry-run` | The same three files | None |
| Write with `vcs-core push` | The same three files | `A.txt`, `B.txt`, `C.txt` |

The script also tries an overlapping change to `A.txt`. Shepherd refuses
that merge and leaves the proposal available for review. The script releases
it and discards another edit. After updating the checkout, it runs one more
task in a fresh process to verify that the combined work is still readable.

In your own workspace, use [the run commands](../concepts/runs.md) to read
each proposal and decide what to keep. Review the preview before writing
to your checkout.

## Continue

- [Grant a task repository access](../guides/grant-repo-access.md) to try a jailed Python body.
- [Review and settle runs](../concepts/runs.md) to see how later tasks use accepted edits.
- [Check the platform limits](../roadmap.md) before trying a live provider.
