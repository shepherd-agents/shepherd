# Release scope and roadmap

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

## What you can try in 0.4.0

- Run a trusted local Python task without credentials.
- Register explicit source or a unique import path, then inspect a retained
  workspace output before deciding whether to accept it.
- Assign grants to disjoint roots, inspect changes per binding and settle
  the complete output.
- Continue from selected and applied edits before updating your checkout.
  The [runs guide](concepts/runs.md) also covers interrupted seals and checkout repair.

## Host requirements

| Route | Requirements |
| --- | --- |
| Local task | CPython 3.11–3.14 in a virtual environment. |
| Prepared workspace | CPython 3.12 on ARM64 macOS with Seatbelt, or ARM64 Linux with Landlock ABI 7 or later (upstream Linux 6.15+), unprivileged with no active capabilities. |
| Optional live Claude demo | A fresh prepared project on ARM64 macOS, the Claude CLI and an authorized account. |

The [quickstart](start/index.md) works without provider credentials. The
runtime installer requires network access unless you pass a matching pinned
archive. Run `shepherd doctor` on the actual host before registering a task.

For the optional live demo, generate the script in a fresh directory with
`shepherd demo write agent-task > agent_task.py` before running `shepherd init`.
Check readiness with `shepherd doctor` and `shepherd doctor claude`. Adding
`--probe` to the Claude check makes a live request. Review the script and
expected costs before running `python agent_task.py`. Inspect the resulting
proposal before choosing a [settlement action](concepts/runs.md).

## Current boundaries

Shepherd is in early alpha. Use a fresh project, keep previous stores intact
and preserve ordinary files. APIs and persisted formats may change between
releases. There is no migration path for older stores. Legacy class
reconstruction is disabled, including reconstruction through transformation
helpers, caches and provider output.

Only the documented tasks, bindings and recovery steps are covered here.
Linked workspace execution, producer attribution, task delegation and
path-specific grants are outside this release. No future release dates are
promised.
