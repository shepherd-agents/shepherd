# Shepherd source tree

The [public distribution](../README.md#installation) is `shepherd-ai`. Import
it as `shepherd`. This release is early alpha. Start with a fresh project and
preserve previous stores separately.

- [Getting started](../docs/shepherd/start/index.md) covers a local Python
  task and a prepared workspace with retained output.
- [Examples](../examples/README.md) include a continuation across process
  restarts and a separate, optional live example.
- [Release scope](../docs/shepherd/roadmap.md) lists host requirements and
  unsupported operations.

## Source layout

- [packages/meta](packages/meta/README.md) exposes the public Python API and CLI.
- [packages/dialect](packages/dialect/README.md) coordinates registration, runs
  and review using [vcs-core](../vcs-core/README.md).
- [packages](packages/) also contains runtime components, development tools
  and experimental code. The [distribution builder](../packaging/shepherd-ai/build.py)
  enumerates the modules included in the public bundle.
- [examples](examples/README.md) under this directory preserves older examples.
- [integration-tests](integration-tests/) contains cross-package checks.

## Contributor guidance

These labels describe the review process for source changes. Public APIs
and stored formats can change between alpha releases.

| Package | Location | Status | Notes |
|---|---|---|---|
| `core` | `packages` | stable | kernel primitives and foundational types |
| `runtime` | `packages` | active | owner-path extraction and runtime layering are still evolving |
| `providers` | `packages` | stable | add provider integrations carefully, but routine work is straightforward |
| `contexts` | `packages` | stable | broadly open for context implementations and maintenance |
| `transform` | `packages` | active | transformation and grounding APIs are still settling |
| `sandboxes` | `packages` | active | execution backends are still changing |
| `export` | `packages` | stable | trajectory/export surface is comparatively settled |
| `authoring` | `packages` | please-ask | workflow and roadmap ownership is still concentrated |
| `tests` | `packages` | stable | shared testing helpers and mocks |
| `meta` | `packages` | stable | public Python API and command-line tools |
| `kernel-v3-reference` | `packages` | experimental/reference | reference interpreter for the v3 kernel draft |
| `banking` | `extras` | stable | domain battery |
| `coding` | `extras` | stable | domain battery |

## Working Agreement

See the [contributor guide](../CONTRIBUTING.md) for setup and
[package guidance](CONTRIBUTING.md) for the review process.
