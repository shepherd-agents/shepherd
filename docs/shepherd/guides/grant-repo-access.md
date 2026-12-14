# Grant a task repository access

> Page status: release-ready
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py

*How-to guide. Give a jailed task one writable directory and one read-only directory.*

## Prepare two directories

Use a [prepared interpreter](../start/index.md#prepare-a-workspace) and a
fresh project. Put a file in each directory before initialization so Shepherd
can adopt both roots as part of the starting workspace.

```bash
mkdir project && cd project
mkdir docs backend
echo '# project' > docs/guide.md
echo '# project' > backend/app.py
```

## Register and run the task

Save the following script as `grants.py` **before** initialization. This
includes it in the starting checkout so a later push can verify your files.

```python
--8<-- "quickstart/grants.py:grants"
```

Initialize the workspace, check readiness and run the script.

```bash
shepherd init --adopt worktree
shepherd doctor
python grants.py
```

The declaration requests read access to `docs` and read-write access to
`backend`. The two `bind` calls supply disjoint roots. Duplicate names and
overlapping roots are refused. The jailed placement enforces writable roots
using Seatbelt or Landlock. Inspect the resolved grants with
`shepherd task show docs.fix`.

## Check the result

The script prints the enforcement mode, the backend changeset and the proposed
file contents.

```text
jail
('backend/candidate.py',)
# fix for #142
```

The binding filter changes what you inspect. Selection accepts the **whole**
output once. A later task can now read the selected file, while your checkout
still lacks `backend/candidate.py`. Use `vcs-core push --dry-run` to preview
the checkout update. The preview reports one operation. When you are ready,
`vcs-core push` writes the new file. See [Runs](../concepts/runs.md) for
more about checkout and recovery.
