# Placements

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Placement determines how the task runs and which restrictions the host enforces.*

| Execution | What to rely on |
| --- | --- |
| Local Python or your own editor | Runs with your privileges. You control external services, costs and what you share. |
| `ws.propose` or `ws.propose_local` | Shepherd checks the path and contents and retains a candidate. This gives no isolation to the program that supplied the text. |
| Managed Claude CLI | Requires a native jail. Network and credential restrictions are advisory. |
| Managed Python | Seatbelt on macOS or Landlock on Linux enforces writable roots. An unavailable jail prevents the run. |

The [quickstart](../start/index.md) needs no worker. Registering
[instructions](tasks.md#declare-instructions) also works without a worker or
provider. Python files require native confinement for both
registration and execution. The [repository access guide](../guides/grant-repo-access.md)
uses `placement="jail"` explicitly. An advisory record provides no OS
guarantee for writes.

## Check what ran

Start with `shepherd doctor` for the portable workflow. A passing result
covers the workspace, declarations and proposals. Check other capabilities
separately on a [supported host](../roadmap.md#host-requirements).

- `shepherd doctor python` checks worker assembly and confined imports.
  Install the interpreter explicitly with `shepherd runtime install`.
- `shepherd doctor claude` checks the CLI and local prerequisites. The
  optional `--probe` contacts the network and can call the model.

Use `--json` on the relevant command to see individual results. An untested
capability needs its own check. After a run, inspect `shepherd run show RUN_ID`
for the enforcement mode and its basis. Read the [permissions](permissions.md)
separately to see which directories the task requested.
