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

Save `ws.ref.id` alongside `run.run_ref`. The workspace ID identifies your
local history. A path can change after restoration and an old path can
acquire a different history. Open the exact project root, compare the full
workspace ID, then use `ws.runs[run_id]` or `ws.runs[run.ref]`. A prefix or
`@latest` cannot substitute for an exact key. This lookup never runs a task.

Use `run.read_text(path)`, `run.read_json(path)` and `run.changed_paths` to
inspect its original result. After `run.select()`, `run.status == "retained"`
describes the recorded attempt and `run.output_state == "selected"` reports
its live decision. Reacquire handles when you reopen the project. A copied
ID or record cannot authorize a new decision after the original session closes.

## Make one decision

Use a full run ID from the JSON listing for settlement. Each successful
decision consumes the whole retained output once.

The corresponding Python methods are `run.select()`, `run.apply()`,
`run.release()` and `run.discard()`. Use `run.trace()` for recorded execution
and `run.output().settlement_evidence()` for a detailed decision receipt.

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

A successful merge can still include old information. Suppose a price was
100. One run changes it to 120 and a second copies the original price into a
new quote. Selecting the first and applying the second leaves a price of
120 and a quote of 100. Their paths differ, so the quote can be applied.
To insist on a current price, read and submit the quote with the same
`repo=` value, then select. If either step reports stale input, read the
current selection and recompute.

## Update the checkout

Preview the file operations with `vcs-core push --dry-run`. Review any
changes in your ordinary files first. When ready, run `vcs-core push`.
This command writes locally and leaves Git remotes alone.

If you edited a file in the checkout after initialization, preserve the
edit. To bring a disjoint local text change into the managed workspace,
use `ws.edit("demo.py", sp.FROM_CHECKOUT)` and inspect
the result. See the [script edit example](../start/index.md#edit-your-script-and-run-again).

If the selected file and your local file diverged from the last checkout,
Shepherd can refuse the update. Copy the local edit somewhere safe,
compare it with the selected version and reconcile the contents. Restore
the expected checkout file only after saving your changes. Propose and
review the reconciled text against a fresh handle before retrying. In
particular, if you selected a captured script and edited it again before
push, save the later version elsewhere. Check the exact selected run, restore
its reviewed bytes and finish that checkout. Reinstate the saved version
and capture it against the new selection.

## Restore a lost checkout

Local history survives deletion of the project directory. From another directory
on the same host, inspect the original workspace and choose a new destination
once Shepherd verifies detachment.

```bash
shepherd workspace list
shepherd workspace info WORKSPACE_ID
shepherd workspace restore WORKSPACE_ID NEW_DIRECTORY
```

If an ordinary push was interrupted, verification may require the original
checkout. Its loss can block both restore and deletion. Retiring a failed
restore attempt cannot redirect a partial ordinary push.

Restore writes the selected files into a fresh Git repository with an empty
index and no commits. Review `git status --ignored` before choosing files to
stage. Uncaptured local edits and old Git history need separate backups.
Pending proposals keep their original decision rights. Return to the
[exact review script](../start/index.md#inspect-a-proposed-edit) in the new
directory with the same pair of IDs.

If a branch switch removes or replaces the project subdirectory, preserve any new contents
and inspect the previous workspace ID. Only when you have verified loss of
the original project prefix inside the same Git worktree, use the reported
attachment ID with `shepherd workspace restore WORKSPACE_ID NEW_DIRECTORY --retire-attachment ATTACHMENT_ID`.
This confirms loss of the old attachment. To start independent history after
replacing an entire main checkout, initialize a different Git repository at
its former root and use `shepherd init --fresh-after OLD_ID`. This requires
a verified replacement with its own `.git` directory. For a linked worktree
or a project subdirectory, start in a new, unused directory. A fresh workspace
cannot recover the previous ID's decisions.

When a restore itself stops, inspect the exact attempt with
`shepherd workspace info WORKSPACE_ID`. Resume the same destination if possible. Only an
unused attempt or a verified lost reservation before publication can be closed
using `shepherd workspace restore WORKSPACE_ID --retire-attempt ATTEMPT_ID`.
History stays detached until a new restore succeeds. To permanently remove a
workspace's local history, review `shepherd workspace delete WORKSPACE_ID`
and its confirmation carefully. Project files and Git metadata stay in place.

## After an interruption

- **Interrupted registration.** If registration reports an operation
  reference, use `ws.tasks.inspect_registration(operation_ref)` to check
  the outcome. Use `ws.tasks.resume_registration(operation_ref)` to
  continue pending work or `ws.tasks.cancel_registration(operation_ref)`
  to cancel before finalization. Inspect the returned receipt.
- **Interrupted proposal.** A run may still appear as running after the process
  stops. Find its full ID with `shepherd run list --json`, then inspect it with
  `shepherd run repair --seal RUN_ID`. Add `--json` for scripts. After
  checkout loss add `--workspace WORKSPACE_ID` to inspection and repair.
  Follow the reported remedy for a verified interrupted handoff.
    - For a retained proposal, run `shepherd run repair --seal RUN_ID --resume`.
      Review the original result with `shepherd run changeset RUN_ID`. The task
      does not run again. Selection and checkout remain separate decisions.
    - To abandon an identified unsealed child or staged text, repeat the
      inspection command with `--cancel`. Cancellation refuses retained proposals.
    - If repair stops, repeat the same command with the same ID. Recovery requires
      one verified owner and an unconsumed proposal to restore. It cannot continue
      an unfinished task. Preserve the store if ownership cannot be verified.
- **Interrupted trace storage.** If inspection reports a required SQLite
  rollback, close other sessions and follow the exact remedy with
  `shepherd run repair --workspace WORKSPACE_ID --trace`. This operates on the
  existing trace database. Preserve a missing or damaged database for diagnosis.
- **Interrupted checkout.** Preserve your files and the workspace store.
  `vcs-core recover-materialization --mode verify` checks the original
  target without writing checkout files. Use `--mode repair` to resume.
  If a path has drifted, inspect and preserve your edits before resolving
  the mismatch. `--mode force` refuses incomplete work.

See the [CLI reference](../reference/cli.md) for command options.
