# Contributing to Shepherd

Thanks for your interest in contributing to Shepherd! This guide covers how to
set up the repository, run the tests, and open a pull request. By participating
in this project, you agree to abide by our [Code of Conduct](CODE_OF_CONDUCT.md).

## Prerequisites

- **Python 3.11+**
- **[uv](https://docs.astral.sh/uv/)** for dependency and workspace management

## Set up the workspace

Shepherd is a [uv](https://docs.astral.sh/uv/) workspace spanning several
packages. Clone the
repo and sync every package together with its dev and test dependencies:

```bash
git clone https://github.com/shepherd-agents/shepherd.git
cd shepherd
uv sync --frozen --all-packages --all-groups --all-extras
```

## Run the tests

Run `make test-portable` for the public CI checks that do not need a native jail.
For prepared tests, use a supported ARM64 host and a CPython 3.12 environment.
Run `uv run shepherd runtime install` before `make release-evidence-quickstart`.

Tests are organized per package, so the most reliable way to run a suite is to
target its package directory:

```bash
# unit tests for the framework spine
uv run --directory shepherd/packages/meta pytest tests/unit

# the execution/store runtime
uv run --directory vcs-core/packages/core pytest tests/unit
```

Some suites need optional extras (for example `--with openai` for provider
tests), and some integration tests need a container runtime such as Podman;
those skip cleanly when the runtime is unavailable.

The top-level `Makefile` bundles the common entry points as a convenience:

```bash
make test         # unit tests across the packages
make lint         # ruff lint
make format       # ruff format
make typecheck    # static type checks
```

## Open a pull request

This repository is Shepherd's public release surface. Public PRs are welcome,
especially for fixes, documentation, examples, and tightly scoped improvements.
Larger feature work and changes that affect architecture, package boundaries, or
release automation may take a staged path with extra review before landing.
For those, maintainers may ask you to start with an issue or design sketch so
the eventual PR stays reviewable and passes the gate suite cleanly.

- Keep PR titles in [Conventional Commits](https://www.conventionalcommits.org/)
  form (`feat:`, `fix:`, `docs:`, `refactor:`, …).
- Describe the motivation, and list what you ran to verify the change.
- Run `make lint` and the relevant tests before pushing.
- If you change project structure, import boundaries, or docs paths, rerun the
  corresponding repo-level checks.

## Releasing

The version in [the facade package](shepherd/packages/meta/pyproject.toml) determines
the wheel, source distribution and matching Git tag. Start from a reviewed, green
revision on `main`. Keep the two files together throughout qualification.

1. Dispatch [the build](.github/workflows/release-build.yml) on that revision.
   It has no publishing permission. Save the candidate manifest and digest from
   the job summary independently of the uploaded files.
2. Download that exact artifact by ID. Verify its hashes, install each distribution
   in a fresh environment and run the installed checks, including the prepared
   workflow on each supported platform. Retain the run, attempt, commit and results.
   Rehearse [the handoff](.github/workflows/release.yml) on the same commit with
   the single-line manifest and `publish` off. A replacement build needs new checks.
3. Obtain release approval for that commit and pair. Protect release tags against
   unauthorized creation, movement and deletion. Create the approved `vX.Y.Z` tag at
   the exact commit and set the `pypi` environment variable `SHEPHERD_RELEASE_SHA256`
   to the independently approved manifest digest.
4. Dispatch the handoff on the tag with the same manifest and `publish` on.
   Require a reviewer on the `pypi` environment and restrict deployments to
   protected release tags. Configure PyPI Trusted Publishing for
   `shepherd-agents/shepherd`, workflow `release.yml`, environment `pypi`.
   The protected job fetches and verifies the original pair again before upload.
5. Check both PyPI hashes and clean installs before announcing. If only one
   file is present, stop and reconcile the exact uploaded bytes before any retry.
   Never replace a published version or silently accept different bytes.

## Package-specific notes

Some packages carry their own contributing notes with local command summaries
and validation loops:

- [`shepherd/CONTRIBUTING.md`](shepherd/CONTRIBUTING.md) — the framework packages
- [`vcs-core/CONTRIBUTING.md`](vcs-core/CONTRIBUTING.md) — the execution/store runtime

## Documentation

User-facing documentation lives at
[docs.shepherd-agents.ai](https://docs.shepherd-agents.ai/) and is authored in
this repo under [`docs/shepherd/`](docs/shepherd/).

## License

By contributing, you agree that your contributions will be licensed under the
[MIT License](LICENSE) that covers this project.
