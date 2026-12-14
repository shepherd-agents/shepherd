# Placements

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Placement determines how the task runs and which restrictions the host enforces.*

| Execution | What to rely on |
| --- | --- |
| Local Python | The script has your own privileges. Only run trusted code. |
| `placement="advisory"` | Shepherd records the requested policy. This placement provides no OS boundary for task writes. |
| `placement="jail"` | Seatbelt on macOS or Landlock on Linux enforces writable roots. An unavailable jail prevents the run. |

The [quickstart](../start/index.md) uses an advisory static provider to
produce a deterministic note. The [repository access guide](../guides/grant-repo-access.md)
uses a jailed Python body. Registration includes confined preparation even
for a later advisory run. Both paths need the [prepared host](../roadmap.md).

## Check what ran

Use `shepherd doctor` before registration. It assembles a scratch runtime
and checks confined imports without downloading an interpreter or calling
a provider. Read `shepherd doctor --json` for individual check results.

After a run, inspect `shepherd run show --latest` for the enforcement mode
and its basis. Read the [permissions](permissions.md) separately to see
which directories the task requested.
