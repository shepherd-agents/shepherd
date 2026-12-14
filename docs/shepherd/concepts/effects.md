# Effects

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Inspect managed changes before accepting them.*

A task may edit files in its own workspace during a run. Shepherd records
the managed changes so you can inspect paths and file contents in a retained
output. In the [quickstart](../start/index.md), the static provider writes
`NOTE.txt`. You can read it with `output.read_text("NOTE.txt")` even though
the file is absent from your checkout.

## Three views of the same edit

1. **Retained output.** The proposal contains the task's changes against its
   starting state. Read paths with `output.changeset().changed_paths`.
2. **Managed workspace.** Selecting a proposal or applying disjoint changes
   updates the state later tasks see.
3. **Checkout.** Preview the pending file changes with `vcs-core push --dry-run`.
   Running `vcs-core push` writes them to your working directory.

A [run record](runs.md) helps explain how the output arose. Its scope is
the managed execution. External activity such as a live model request can
incur costs even if you discard the output. Discarding cannot undo external
side effects. Review [placements](placements.md) before running code.
