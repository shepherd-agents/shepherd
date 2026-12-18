# Effects

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Inspect managed changes before accepting them.*

The [quickstart](../start/index.md) proposes a file named `NOTE.txt`.
You can inspect the text immediately even though the file is absent
from your checkout. Which version you read depends on which result
you want to see.

## Three views of the same edit

1. **Run snapshot.** Inspect one run with `run.changed_paths`
   and `run.read_text("NOTE.txt")`. This snapshot stays tied to the
   files the task started with.
2. **Managed workspace.** Select a proposal or apply disjoint changes.
   Read the combined result with `ws.read_text("NOTE.txt")`. To base an
   edit on this exact selection, pass the same `repo = ws.git_repo()` value
   to both the read and the edit.
3. **Checkout.** Preview the pending file changes with `vcs-core push --dry-run`.
   Running `vcs-core push` writes them to your working directory.

A file edited in your checkout stays local until you explicitly bring it
into the managed workspace. See [Runs](runs.md#update-the-checkout) for
the steps to review it.

## Supply a text edit

Use `ws.edit(path, text)` for a single new or existing regular, non-executable file.
Choose a relative path under an existing directory. Links, protected paths
and directory traversal are refused. Selected text reads and proposals accept
up to 1 MiB (1,048,576 bytes) of UTF-8 without NUL bytes. Line endings and
trailing newlines are preserved. You cannot delete files or change their
permissions with this editor. If the selected state has advanced, get a
fresh handle and check the file again before proposing an edit.

A [run record](runs.md) documents managed work. The application that supplies
text chooses whether to send anything to a model. A live request can incur
costs even if you discard the output. Discarding cannot undo external side
effects. Keep secrets out of snapshots, task definitions and arguments.
Review [placements](placements.md) before running code.
