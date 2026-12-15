# Release scope and roadmap

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

## What you can try in 0.4.0

Start with the [offline quickstart](start/index.md). Bring your own text,
inspect an edit, then let a second editor continue from the accepted result.
[Merge disjoint edits](start/index.md#combine-two-edits) and read the combined
files before updating your checkout.

You can also [declare instructions](concepts/tasks.md) for an agent, or
[run a Python task](guides/grant-repo-access.md) with read-only access to
documentation and write access to code. Every proposal goes through the
same [review and decision](concepts/runs.md).

## Host requirements

Use Git and a CPython 3.11–3.14 client in a virtual environment. These are
the supported combinations for this release.

| Host | Text proposals, declarations and review | Managed Python | Managed Claude CLI |
| --- | --- | --- | --- |
| Linux x86-64, glibc | Yes | Outside this release | Outside this release |
| Linux ARM64, glibc | Yes | Landlock ABI 7 or later | Outside this release |
| Apple Silicon macOS | Yes | Seatbelt | Seatbelt, CPython 3.12 client and a signed-in CLI |

The portable workflow runs without a model account, privileged container,
special mounts or an installed worker. Windows and Intel Macs are outside
the release matrix. To use your own editor or model on any supported host,
[pass the revised text](start/index.md#bring-your-own-editor) to Shepherd.

- Run `shepherd doctor` for the portable workflow.
- For Python tasks, install the verified CPython 3.12.13 worker interpreter
  with `shepherd runtime install`. An offline install accepts a matching
  archive via `--archive PATH`. Run `shepherd doctor python` before
  registration. On Linux, use an unprivileged account with no active
  capabilities. Landlock ABI 7 is available in upstream Linux 6.15.
- For Claude, use `shepherd doctor claude`. The optional `--probe` contacts
  the network and may call the model. Python worker installation is unnecessary.

## Try the live demo

In a fresh directory on a supported Mac, generate and inspect the script.
Check the project for anything you would not want to share with the provider.

```bash
shepherd demo write agent-task > agent_task.py
shepherd init
shepherd doctor claude
```

Running `python agent_task.py` makes a **live request** that can incur costs.
Review the proposed program and the [access granted](concepts/placements.md)
before accepting or executing any generated code.

## Current boundaries

Shepherd is in early alpha. Use a fresh project, keep previous stores intact
and preserve ordinary files. APIs and persisted formats may change between
releases. There is no migration path for older stores. Legacy class
reconstruction is disabled for direct loading, transformation helpers,
caches and provider output.

Linked workspace execution, producer attribution, task delegation and
path-specific grants are outside this release. The managed Claude route
accepts one repository. No future release dates are promised.
