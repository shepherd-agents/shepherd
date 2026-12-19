# Grant a task repository access

> Page status: release-ready
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py

*How-to guide. Give a jailed Python task one writable directory and one read-only directory.*

## Prepare two directories

Use a virtual environment outside the new project with `shepherd-ai` installed.
This example requires Git, CPython 3.11–3.14 and a
[host that can run the worker](../roadmap.md#host-requirements).
On Apple Silicon, the jail uses Seatbelt. On glibc Linux ARM64, run as an
unprivileged user with no active capabilities and Landlock ABI 7 or later.

Install the verified interpreter once. For an offline installation, use
`shepherd runtime install --archive PATH` with the pinned archive for your host.

```bash
shepherd runtime install
mkdir project && cd project
mkdir docs backend
echo '# project' > docs/guide.md
echo '# project' > backend/app.py
```

## Write the task

Save this file as `tasks.py`. The worker reads the title in the documentation
and writes a new file under the backend root. Paths in the function are
relative to their respective directories.

```python title="tasks.py"
--8<-- "quickstart/tasks.py:body"
```

A `TaskRepo` reads and writes **bytes**. The `May[TaskRepo, ReadOnly]` annotation
limits the first parameter to reads. The bare `TaskRepo` permits writes.
Keep the implementation in this single source file. The worker has CPython
3.12.13, its standard library and the Shepherd task types. It does not have
your project's other modules or the third-party packages in your virtual
environment. Use syntax and imports the worker supports.

## Register and run the task

Save the calling script separately as `grants.py`. It binds two disjoint
directories and supplies the handles by parameter name.

```python title="grants.py"
--8<-- "quickstart/grants.py:grants"
```

Initialize **after saving both files**. Check that the worker can start, then
run the script. Explicit file registration works even with Python's isolated
mode (`-I`).

```bash
shepherd init --adopt worktree
shepherd doctor python
python -I grants.py
shepherd task show tasks.fix
```

The task description starts with `docs read-only / backend read-write`.
Duplicate names and overlapping roots are refused. Seatbelt or Landlock
enforces writable roots for this [placement](../concepts/placements.md).

## Check the result

The script prints a run ID followed by the enforcement mode, the changes for
the backend binding and the proposed file contents.

```text
jail
('backend/candidate.py',)
# project fix for #142
```

The binding filter changes what you inspect. Selection accepts the **whole**
proposal once. Replace `RUN_ID` with the ID printed by the script.

```bash
shepherd run changeset RUN_ID --read backend/candidate.py
shepherd run select RUN_ID
vcs-core push --dry-run
```

The managed workspace now includes the new file. Your checkout still lacks
`backend/candidate.py`. The preview reports one operation. When ready, run
`vcs-core push` to write the file locally. See [Runs](../concepts/runs.md)
for checkout and recovery.
