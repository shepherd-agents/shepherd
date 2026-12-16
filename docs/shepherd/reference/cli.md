# CLI

> Page status: release-ready
> Source state: checked-fixture
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/gen_cli_reference.py --check

*Reference. These help blocks come from installed commands.*

Start with the [quickstart](../start/index.md). Use `shepherd run list --json`
to find a full run ID. You can inspect the latest changeset with `--latest`.
Use the exact ID for a decision. Only one decision can consume an output.

[Selecting or applying](../concepts/runs.md) advances the managed workspace.
To update your checkout, first preview the effect with `vcs-core push --dry-run`.

## `shepherd`

```text
Usage: shepherd [OPTIONS] COMMAND [ARGS]...

  Shepherd — effect-based AI agent framework.

Options:
  --version  Show the version and exit.
  --help     Show this message and exit.

Commands:
  demo     Emit checked-in quickstart demo scripts.
  doctor   Check the portable workspace, declarations and proposals.
  init     Initialize PATH as a Shepherd workspace.
  package  Create and manage Shepherd extension packages.
  run      Inspect runs and settle retained outputs; start is a fenced...
  runtime  Manage the interpreter used by prepared tasks.
  task     Manage and inspect task-library entries.
```

## `shepherd demo`

```text
Usage: shepherd demo [OPTIONS] COMMAND [ARGS]...

  Emit checked-in quickstart demo scripts.

Options:
  --help  Show this message and exit.

Commands:
  write  Write demo NAME to standard output.
```

## `shepherd demo write`

```text
Usage: shepherd demo write [OPTIONS] {agent-task|claude-readme|offline-
                           task|quickstart|world-channel}

  Write demo NAME to standard output.

Options:
  --help  Show this message and exit.
```

## `shepherd runtime`

```text
Usage: shepherd runtime [OPTIONS] COMMAND [ARGS]...

  Manage the interpreter used by prepared tasks.

Options:
  --help  Show this message and exit.

Commands:
  install  Install or repair the verified interpreter layer for this host.
```

## `shepherd runtime install`

```text
Usage: shepherd runtime install [OPTIONS]

  Install or repair the verified interpreter layer for this host.

  Use CPython 3.11 through 3.14 on a supported ARM64 host. Downloads the
  pinned CPython 3.12.13 worker interpreter if needed. Proposals, agent
  declarations and local tasks do not need this step.

Options:
  --archive FILE  Verify a local copy of the pinned archive instead of
                  downloading it.
  --help          Show this message and exit.
```

## `shepherd init`

```text
Usage: shepherd init [OPTIONS] [PATH]

  Initialize PATH as a Shepherd workspace.

  This creates or reuses ``.vcscore`` in PATH, validates the workspace-control
  substrate, and leaves ordinary Git history untouched. Use ``sp package init
  NAME`` for package scaffolding.

Options:
  --backend [auto|clonefile|fuse|kernel|copy]
                                  Filesystem carrier backend to validate with.
                                  [default: auto]
  --adopt [none|git-head|worktree]
                                  Record an existing project baseline into
                                  Shepherd custody.  [default: worktree]
  --init-git / --no-init-git      Initialize a Git repository when PATH is not
                                  already inside one.  [default: init-git]
  --help                          Show this message and exit.
```

## `shepherd doctor`

```text
Usage: shepherd doctor [OPTIONS] [COMMAND] [ARGS]...

  Check the portable workspace, declarations and proposals.

  Use doctor python for the optional worker or doctor claude for the CLI. No
  automatic downloads or provider calls.

Options:
  --json                          Emit machine-readable readiness JSON.
  --backend [auto|clonefile|fuse|kernel|copy]
                                  Workspace backend to validate.  [default:
                                  auto]
  --help                          Show this message and exit.

Commands:
  claude  Check whether the live Claude runtime lane is available.
  python  Check worker assembly, the workspace image and confined imports.
```

## `shepherd doctor python`

```text
Usage: shepherd doctor python [OPTIONS]

  Check worker assembly, the workspace image and confined imports.

Options:
  --json                          Emit machine-readable readiness JSON.
  --backend [auto|clonefile|fuse|kernel|copy]
  --help                          Show this message and exit.
```

## `shepherd doctor claude`

```text
Usage: shepherd doctor claude [OPTIONS]

  Check whether the live Claude runtime lane is available.

Options:
  --json                          Emit machine-readable readiness JSON.
  --backend [auto|clonefile|fuse|kernel|copy]
                                  Workspace backend to validate.  [default:
                                  auto]
  --probe                         Check Claude CLI auth under Shepherd's
                                  scrubbed config/seeding conditions (reaches
                                  the network; may briefly call the model).
                                  Not a jailed run.
  --help                          Show this message and exit.
```

## `shepherd task`

```text
Usage: shepherd task [OPTIONS] COMMAND [ARGS]...

  Manage and inspect task-library entries.

Options:
  --help  Show this message and exit.

Commands:
  list      List task summaries from the selected task ledger.
  register  Register a task import path as an active task version.
  resolve   Resolve a task ref to an exact artifact lock.
  show      Show one task definition and its signature/permission surface.
```

## `shepherd task list`

```text
Usage: shepherd task list [OPTIONS]

  List task summaries from the selected task ledger.

Options:
  --status TEXT  Only include task versions with this status.
  --prefix TEXT  Only include task ids with this prefix.
  --json         Emit the raw JSON payload.
  --help         Show this message and exit.
```

## `shepherd task register`

```text
Usage: shepherd task register [OPTIONS] SOURCE

  Register a task import path as an active task version.

Options:
  --task-id TEXT      Task id to record; defaults to the import path with ':'
                      replaced by '.'.
  --may-default TEXT  Default may profile recorded for future runs.
  --metadata TEXT     JSON object metadata.  [default: {}]
  --help              Show this message and exit.
```

## `shepherd task show`

```text
Usage: shepherd task show [OPTIONS] TASK_REF

  Show one task definition and its signature/permission surface.

Options:
  --json  Emit the raw JSON payload.
  --help  Show this message and exit.
```

## `shepherd run`

```text
Usage: shepherd run [OPTIONS] COMMAND [ARGS]...

  Inspect runs and settle retained outputs; start is a fenced compatibility
  entry point.

Options:
  --help  Show this message and exit.

Commands:
  apply                           Apply one retained run output onto...
  changeset                       Inspect the read-only changeset view...
  discard                         Discard one retained run output as...
  list                            List run summaries from the selected...
  output-citations                List raw run-ledger output citations...
  outputs                         List product run outputs after...
  publish-retained-workspace-output
                                  Publish or repair the retained...
  release                         Release one retained run output...
  repair                          Inspect an interrupted run or...
  select                          Select one retained run output into...
  show                            Show one run record from the...
  start                           Run the fenced compatibility start...
  trace                           Print the materialized trace...
  trace-revision                  Print the run-trace summary for one...
  vcscore                         Show the vcs-core citations carried...
```

## `shepherd run list`

```text
Usage: shepherd run list [OPTIONS]

  List run summaries from the selected run ledger.

Options:
  --status TEXT        Only include runs with this status.
  --task-id TEXT       Only include runs for this task id.
  --max-count INTEGER  Return at most this many latest runs.
  --json               Emit the raw JSON payload.
  --help               Show this message and exit.
```

## `shepherd run show`

```text
Usage: shepherd run show [OPTIONS] [RUN_REF]

  Show one run record from the selected run ledger.

Options:
  --latest  Show the latest run.
  --json    Emit the raw JSON payload.
  --help    Show this message and exit.
```

## `shepherd run trace`

```text
Usage: shepherd run trace [OPTIONS] [RUN_REF]

  Print the materialized trace associated with one run ref.

Options:
  --latest  Show the latest run trace.
  --events  Print the full event list too.
  --json    Emit the raw JSON payload.
  --help    Show this message and exit.
```

## `shepherd run changeset`

```text
Usage: shepherd run changeset [OPTIONS] [RUN_REF]

  Inspect the read-only changeset view for one retained run output.

Options:
  --trace-store FILE
  --output-name TEXT  Run output name to inspect.  [default: workspace]
  --binding TEXT      Only include outputs for this binding.
  --state TEXT        Only include outputs with this retained-output state.
  --latest            Inspect the latest run.
  --read PATH         Print one changed file's content instead of the summary.
  --json              Emit the raw JSON payload.
  --help              Show this message and exit.
```

## `shepherd run select`

```text
Usage: shepherd run select [OPTIONS] RUN_REF

  Select one retained run output into its live parent world.

Options:
  --trace-store FILE
  --output-name TEXT  Run output name to settle.  [default: workspace]
  --binding TEXT      Only include outputs for this binding.
  --help              Show this message and exit.
```

## `shepherd run apply`

```text
Usage: shepherd run apply [OPTIONS] RUN_REF

  Apply one retained run output onto its (possibly advanced) parent world.

  Whole-output three-way settlement: succeeds only when the run's delta and
  the parent's changes since the fork basis are path-disjoint; fails closed on
  any overlap (use release/discard, or re-run against the current parent).

Options:
  --trace-store FILE
  --output-name TEXT  Run output name to settle.  [default: workspace]
  --binding TEXT      Only include outputs for this binding.
  --help              Show this message and exit.
```

## `shepherd run release`

```text
Usage: shepherd run release [OPTIONS] RUN_REF

  Release one retained run output without selecting it.

Options:
  --trace-store FILE
  --output-name TEXT  Run output name to settle.  [default: workspace]
  --binding TEXT      Only include outputs for this binding.
  --help              Show this message and exit.
```

## `shepherd run discard`

```text
Usage: shepherd run discard [OPTIONS] RUN_REF

  Discard one retained run output as explicit non-application.

Options:
  --trace-store FILE
  --output-name TEXT  Run output name to settle.  [default: workspace]
  --binding TEXT      Only include outputs for this binding.
  --help              Show this message and exit.
```

## `shepherd run repair`

```text
Usage: shepherd run repair [OPTIONS]

  Inspect an interrupted run or reclaim orphaned operations.

  With --seal RUN_ID, inspect one exact run. Add --cancel to abandon a
  verified unsealed attempt or --resume to restore a retained proposal for
  review. Neither action selects a proposal or updates checkout files.

  Without --seal, reclaim orphaned operations only. Starting another run can
  also reclaim them.

Options:
  --json         Emit the result as JSON.
  --seal RUN_ID  Inspect an interrupted seal by full run ID.
  --cancel       Archive that unsealed child and cancel the run.
  --resume       Finish publishing a retained proposal without running the
                 task again.
  --help         Show this message and exit.
```

## `vcs-core push`

```text
Usage: vcs-core push [OPTIONS]

  Materialize accepted workspace state and pending substrate operations.

  Workspace selection and physical materialization are separate. Stop the
  active session before push. Physical drift refuses before destructive
  writes; completion records the exact verified target, including after
  recovery.

Options:
  --dry-run     Preview without executing
  --up-to TEXT  Stop before phase (auto, compensable, none)
  --help        Show this message and exit.
```

## `vcs-core recover-materialization`

```text
Usage: vcs-core recover-materialization [OPTIONS] [PATH]

  Recover dirty-push and materialization-run state.

Options:
  --mode [repair|verify|force]  Filesystem runs: repair resumes the original
                                target; verify checks without file writes;
                                force refuses incomplete work.  [default:
                                repair]
  --help                        Show this message and exit.
```

## `shepherd package`

```text
Usage: shepherd package [OPTIONS] COMMAND [ARGS]...

  Create and manage Shepherd extension packages.

Options:
  --help  Show this message and exit.

Commands:
  init  Create a new Shepherd package.
```
