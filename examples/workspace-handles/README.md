# P-030 Workspace Handle Examples

Start with [continue_after_apply.py](continue_after_apply.py). Run
`python examples/workspace-handles/continue_after_apply.py` with Git and Python.
Add `--backend copy` to request the portable filesystem carrier. To run the same
story with managed Python, install the worker with `shepherd runtime install`,
check `shepherd doctor python` and use `--prepared`. The following Python examples
also require the worker.


These examples show the current public P-030 workspace-handle floor as ordinary
Python programs.

```bash
uv run python examples/workspace-handles/best_of_n.py
uv run python examples/workspace-handles/retry_until_acceptable.py
uv run python examples/workspace-handles/apply_onto_moved_workspace.py
```

By default each script creates a temporary vcs-core workspace, runs the example,
prints a JSON summary, and removes the workspace. Pass `--workspace PATH` to use
a specific workspace directory, and pass `--keep` to retain a generated
temporary workspace for inspection.

The demonstrated floor is intentionally narrow:

- acquire `workspace.git_repo()`;
- run through `workspace.tasks.task(...).run(repo=...)`;
- inspect `WorkspaceRun.output().changeset()` or retained files;
- inspect persisted authority evidence with `WorkspaceRun.authority()`,
  `RunOutput.run_authority()`, and `RunOutput.settlement_policy()`;
- settle `RunOutput` custody with `workspace.select(...)`,
  `workspace.apply(...)`, `workspace.release(...)`, or `workspace.discard(...)`;
- reacquire `workspace.git_repo()` after selection.

Selection makes the accepted files the input to subsequent tasks. To make those files available in
the ordinary checkout, close the workspace host and materialize explicitly with the existing
vcs-core command, then reopen the workspace:

```bash
uv run python examples/workspace-handles/best_of_n.py --workspace /tmp/shepherd-example
# The example selects the winning output and closes its Python workspace host.
cd /tmp/shepherd-example
vcs-core push --dry-run
vcs-core push
```

Reopen that directory through the same `open_workspace(root)` helper in
[`_support.py`](_support.py) used by these programs.
Repeating push plans no file work for the completed target. Push preserves unrelated adopted files
and refuses physical drift or unsupported write targets before overwriting them. A discarded or
unselected output is never the materialization source.

An interrupted materialization retains its original target and completed baseline. From the closed
workspace, `vcs-core recover-materialization --mode repair .` resumes paths that still match that
baseline or target, then verifies completion. Use `--mode verify` to finalize an already complete
physical target without writing files. `--mode force` refuses an incomplete filesystem run. Missing,
corrupt or old pre-1.0 run/checkpoint formats fail closed and remain available for inspection; there is
no automatic conversion or implicit abandonment. Fresh `vcs-core init` establishes the new checkpoint;
use the existing `init --adopt` options when starting with existing files.

These scripts demonstrate the settlement spelling as ordinary Python, including whole-output
three-way `apply`. They do not expose `best_of_n`/`gather` framework combinators, public
direct-authority launch, sub-root grants, per-binding settlement, durable child runtime, or
cross-substrate transitions. Public per-binding `May[...]` and named-binding syntax are documented
in the root README; these three single-binding examples do not duplicate that walkthrough.
