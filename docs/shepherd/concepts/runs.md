# Runs

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Inspect a proposal, decide once and continue from the selected state.*

## Inspect a run

A retained run records a proposal alongside the managed workspace. Start
with its status, execution evidence and changed paths.

```bash
shepherd run list --json
shepherd run show --latest
shepherd run changeset --latest
```

When a trace is available, `shepherd run trace --latest --events` shows its
recorded events. Use `shepherd run changeset RUN_ID --read PATH` to inspect
a specific file. Recheck the exact run before deciding if other work has
started since your last inspection.

## Make one decision

Use a full run ID from the JSON listing for settlement. Each successful
decision consumes the whole retained output once.

| Command | Decision |
| --- | --- |
| `shepherd run select RUN_ID` | Accept the result on its original basis. |
| `shepherd run apply RUN_ID` | Merge disjoint edits when the managed workspace has advanced. |
| `shepherd run release RUN_ID` | Finish review without advancing the workspace. The quickstart demonstrates retained reads afterward. |
| `shepherd run discard RUN_ID` | Decline the proposal. This records the decision without promising erasure. |

For example, two tasks start from the same state and propose `A.txt` and
`B.txt`. Select the first and apply the second. A third task now sees both
files. A conflicting edit to `A.txt` can be refused and left unconsumed.
The [continuation example](https://github.com/shepherd-agents/shepherd/blob/main/examples/workspace-handles/continue_after_apply.py)
demonstrates these decisions across process restarts.

## Update the checkout

Preview the file operations with `vcs-core push --dry-run`. Review any
changes in your ordinary files first. When ready, run `vcs-core push`.
This is a local checkout operation and does not publish to a Git remote.

## After an interruption

- **Unfinished seal.** If the task completed but the coordinator stopped before
  retaining its proposal, inspect `shepherd run repair --seal RUN_ID`. This
  includes tasks that wrote no files. Add `--json` for machine-readable output.
  If Shepherd identifies the child you intend to abandon, repeat with
  `--cancel`. This archives that child and cancels its run. If cancellation
  was interrupted, repeat the same command to finish it. This cannot settle
  a retained proposal or recover an arbitrary process failure.
- **Interrupted checkout.** Preserve your files and the workspace store.
  `vcs-core recover-materialization --mode verify` checks the original
  target without writing checkout files. Use `--mode repair` to resume.
  If a path has drifted, inspect and preserve your edits before resolving
  the mismatch. `--mode force` refuses incomplete work.

See the [CLI reference](../reference/cli.md) for command options.
