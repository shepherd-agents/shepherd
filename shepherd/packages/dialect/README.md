# shepherd-dialect

The Shepherd dialect coordinates task registration, execution, output
inspection and settlement over vcs-core. See the
[workspace guide](../../../docs/shepherd/start/index.md) for a complete run.

vcs-core supplies reversible scopes, confined process launch and retained
output storage. The dialect resolves tasks and providers and translates
permissions into a launch policy. Keep dependencies on the public
`vcs_core.runtime_api`, `vcs_core.spi` and `vcs_core.runtime_substrate` surfaces.

```bash
uv run --package shepherd-dialect pytest
```

## Prepared and live execution

Start with the [prepared host requirements](../../../docs/shepherd/roadmap.md).
The public quickstart uses a static provider with advisory placement.
The [named bindings example](../../../docs/shepherd/guides/grant-repo-access.md)
uses a jailed Python body to enforce writable roots.

The [optional Claude demo](../../../README.md#optional-claude-example) requires
a supported macOS host, the CLI and an authorized account. Check readiness
with `shepherd doctor claude`. An explicit `--probe` makes a live request.
Review the generated script and expected costs before running it.

## Dialect authoring helpers

Use declared functions for local tasks or register explicit source or a
unique import path for prepared execution. Legacy class reconstruction is disabled.

For a registered declaration, inspect resolved grants with
`shepherd task show TASK_ID`. A task can request a read-only or writable
repository in its signature. Review the
[permissions guide](../../../docs/shepherd/concepts/permissions.md) and
[placement rules](../../../docs/shepherd/concepts/placements.md) together.
Source validation alone gives no OS enforcement.
