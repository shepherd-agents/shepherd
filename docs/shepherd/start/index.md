# Getting started

> Page status: release-ready
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py

*Quickstart. Propose a note, review it and let a second editor continue before checkout.*

You need Git and CPython 3.11–3.14 on Apple Silicon or glibc Linux
(x86-64 or ARM64). Once installed, the examples here run offline. You
can try them without a model account, a Python worker or a privileged
container. Other kinds of work have [additional requirements](../roadmap.md).

**Early alpha.** Start in a new project. Keep earlier stores intact.
Workspace formats can change and there is no migration.

## Prepare a workspace

In a virtual environment outside the project, run the following commands.

```bash
python -m pip install shepherd-ai
mkdir shepherd-demo && cd shepherd-demo
```

Save this script as `demo.py`. You choose the destination and supply the new text.

```python title="demo.py"
--8<-- "quickstart/world_hero.py:hero"
```

Initialize the workspace **after saving the script**. Shepherd records
the project's initial files so it can detect later edits. It adopts regular
files, including executables, and excludes Git-ignored untracked files.
Keep symlinks and Git submodules outside the adopted files. The text editor
accepts one new or existing non-executable regular file in an existing
directory, up to 1 MiB of UTF-8 without NUL bytes. It cannot delete files
or change permissions.

```bash
shepherd init
shepherd doctor
python demo.py
```

For a packaged starter in another fresh directory, run
`shepherd demo write quickstart > demo.py` before `shepherd init`.
That version proposes `SHEPHERD_QUICKSTART.txt` and prints commands
containing the full run ID.

## Inspect a proposed edit

Your script prints the workspace ID beside the checkout path, followed by
the run ID. Save both IDs together outside this directory. The final lines show
the changed paths and proposed contents.

```text
('NOTE.txt',)
Ready for review.
```

There is still no `NOTE.txt` in your directory. The proposal lives in a
retained output that you can read after the script exits. Replace `RUN_ID`
with the full ID printed by the script.

```bash
shepherd run changeset RUN_ID --read NOTE.txt
shepherd run show RUN_ID
```

To continue the example, accept the proposal into the managed workspace.

```bash
shepherd run select RUN_ID
```

You can also [decline the proposal](../concepts/runs.md#make-one-decision).
Choose once per output. Selecting advances the files available to the next run.
It leaves your checkout untouched.

To check that decision after restarting, save this as `review.py` outside the
project and run `python /path/to/review.py WORKSPACE_ID RUN_ID` in the project.

```python title="review.py"
--8<-- "quickstart/reopen.py:reopen"
```

The original run has status `retained` and its output state is now `selected`.
Use `shepherd run show RUN_ID` and `shepherd run outputs RUN_ID` to check the
same two facts in the shell. A second decision on the same result is refused.

## Compare two proposals

Try this independent example in another empty directory.

```bash
printf '%s\n' '{"theme":"light","language":"fr"}' > settings.json
shepherd init
```

Both proposals change the theme. The first drops the language preference.
This example explicitly keeps the second and discards the first.

```python
--8<-- "quickstart/settings.py:settings"
```

The selected settings now contain dark mode and French. The checkout
still contains light mode. Return to the first project for the next step.

## Bring your own editor

Open a Python prompt in the same directory and paste the following block.
The function takes the selected text and returns a replacement. You can
substitute your own tool or model client for `edit`. Your application controls
any external request and its costs. Shepherd receives only the text you submit
and your chosen destination.

```python
--8<-- "quickstart/edit.py:edit"
```

The second run reads the accepted note and proposes `Reviewed by the team.`
The same `repo` pins the read and submission to one selection. If the selection
changes before submission, read it again and recompute the edit before retrying.
Exit the prompt. Use its new ID in place of `SECOND_ID`.

```bash
shepherd run changeset SECOND_ID --read NOTE.txt
shepherd run select SECOND_ID
vcs-core push --dry-run
```

Preview reports the pending local change. When ready, run `vcs-core push`.
Now `NOTE.txt` contains the second version. Running the same checkout command
again reports zero operations.

## Edit your script and run again

In `demo.py`, change `Ready for review.` to `Draft ready.` and run
`python demo.py` again. Keep this third run ID. You have two separate
changes to review, the new note and your physical edit to `demo.py`.
In a Python prompt, propose that local edit explicitly.

```python
--8<-- "quickstart/local_edit.py:local"
```

Exit the prompt. Inspect the proposed script before accepting it. Replace
`DRIVER_ID` with the ID from the prompt and `THIRD_ID` with the ID for
the note.

```bash
shepherd run changeset DRIVER_ID --read demo.py
shepherd run select DRIVER_ID
shepherd run apply THIRD_ID
vcs-core push --dry-run
```

The changes touch different files, so you can combine them. After
review, run `vcs-core push` again. The edited script stays intact.
If you changed the same file differently in both places, [review the
conflict](../concepts/runs.md#update-the-checkout) before retrying.

## Combine two edits

To explore the same decisions in a disposable project, download
[continue_after_apply.py](https://github.com/shepherd-agents/shepherd/blob/main/examples/workspace-handles/continue_after_apply.py)
outside your managed workspace. Run it in the same Python environment.

```bash
python -I continue_after_apply.py
```

The example starts two proposals from the same files, attempts an
overlapping change and continues in a new process. Follow the run IDs
it prints. The project's original `keep.txt` stays unchanged.

| Decision | What the next run sees | New files in the checkout |
| --- | --- | --- |
| Propose two edits on the original files | Neither proposal yet | None |
| Select the first result | `A.txt` | None |
| Apply the second result | `A.txt` and `B.txt` | None |
| Reopen, read both files and select the third result | Both inputs and `C.txt` containing `AB` | None |
| Preview with `vcs-core push --dry-run` | The same three files | None |
| Write with `vcs-core push` | The same three files | `A.txt`, `B.txt`, `C.txt` |

Add `--prepared` after [setting up the worker](../guides/grant-repo-access.md)
to repeat the example with jailed Python tasks.

## Continue

- [Declare a task](../concepts/tasks.md) to delegate an edit to Claude.
- [Grant repository access](../guides/grant-repo-access.md) to run Python on two directories.
- [Review and settle runs](../concepts/runs.md) to inspect the files, handle conflicts and recover interrupted work.
