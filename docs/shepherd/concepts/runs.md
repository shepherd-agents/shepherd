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
| `shepherd run release RUN_ID` | Finish review without advancing the workspace. Keep the retained result available for inspection. |
| `shepherd run discard RUN_ID` | Decline the proposal. This records the decision without promising erasure. |

For example, two tasks start from the same state and propose `A.txt` and
`B.txt`. Select the first and apply the second. A third task now sees both
files. The retained output for the second task still lacks `A.txt`. Use
`ws.read_text` with a fresh `ws.git_repo()` handle to read the combined
state. Reusing a stale handle can fail. A conflicting edit to `A.txt` can
be refused and left unconsumed.
The [continuation example](https://github.com/shepherd-agents/shepherd/blob/main/examples/workspace-handles/continue_after_apply.py)
demonstrates these decisions across process restarts.

## Update the checkout

Preview the file operations with `vcs-core push --dry-run`. Review any
changes in your ordinary files first. When ready, run `vcs-core push`.
This command writes locally and leaves Git remotes alone.

If you edited a file in the checkout after initialization, preserve the
edit. To bring a disjoint local text change into the managed workspace,
use `ws.propose_local(repo=ws.git_repo(), path="demo.py")` and inspect
the result. See the [script edit example](../start/index.md#edit-your-script-and-run-again).

If the selected file and your local file diverged from the last checkout,
Shepherd can refuse the update. Copy the local edit somewhere safe,
compare it with the selected version and reconcile the contents. Restore
the expected checkout file only after saving your changes. Propose and
review the reconciled text against a fresh handle before retrying.

## After an interruption

- **Interrupted registration.** If registration reports an operation
  reference, use `ws.tasks.inspect_registration(operation_ref)` to check
  the outcome. Use `ws.tasks.resume_registration(operation_ref)` to
  continue pending work or `ws.tasks.cancel_registration(operation_ref)`
  to cancel before finalization. Inspect the returned receipt.
- **Interrupted proposal.** A run may still appear as running after the process
  stops. Find its full ID with `shepherd run list --json`, then inspect it with
  `shepherd run repair --seal RUN_ID`. Add `--json` for scripts. If opening the
  project reports an interrupted seal lifecycle, first run
  `vcs-core activate --recover-lifecycle resume`.
    - For a retained proposal, run `shepherd run repair --seal RUN_ID --resume`.
      Review the original result with `shepherd run changeset RUN_ID`. The task
      does not run again. Selection and checkout remain separate decisions.
    - To abandon an identified unsealed child or staged text, repeat the
      inspection command with `--cancel`. Cancellation refuses retained proposals.
    - If repair stops, repeat the same command with the same ID. Recovery requires
      one verified owner and an unconsumed proposal to restore. It cannot continue
      an unfinished task. Preserve the store if ownership cannot be verified.
- **Interrupted checkout.** Preserve your files and the workspace store.
  `vcs-core recover-materialization --mode verify` checks the original
  target without writing checkout files. Use `--mode repair` to resume.
  If a path has drifted, inspect and preserve your edits before resolving
  the mismatch. `--mode force` refuses incomplete work.

See the [CLI reference](../reference/cli.md) for command options.
