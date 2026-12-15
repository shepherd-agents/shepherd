<div align="center">
<img src="https://shepherd-agents.ai/assets/logo-shepherd.svg" alt="Shepherd" width="140">
<h1>Shepherd: Programmable Meta-Agents via Reversible Execution Traces</h1>

![Status: Alpha](https://img.shields.io/badge/status-alpha-orange?style=for-the-badge) [![PyPI](https://img.shields.io/pypi/v/shepherd-ai?style=for-the-badge&logo=pypi&logoColor=white)](https://pypi.org/project/shepherd-ai/) [![Python](https://img.shields.io/pypi/pyversions/shepherd-ai?style=for-the-badge&logo=python&logoColor=white&label=)](https://pypi.org/project/shepherd-ai/) [![Homepage](https://img.shields.io/badge/Homepage-4d8cd8?style=for-the-badge&logo=google-chrome&logoColor=white)](https://shepherd-agents.ai/) [![Docs](https://img.shields.io/badge/Docs-4d8cd8?style=for-the-badge&logo=materialformkdocs&logoColor=white)](https://docs.shepherd-agents.ai/) [![Paper](https://img.shields.io/badge/Paper-2605.10913-red?style=for-the-badge)](https://arxiv.org/abs/2605.10913) [![Blog](https://img.shields.io/badge/Blog-4d8cd8?style=for-the-badge)](https://shepherd-agents.ai/blog)
</div>

---

> [!IMPORTANT]
> **Shepherd is in early alpha** and under active development.
> APIs may still change between releases. Feedback and issues are very welcome!

<p align="center">
  <a href="#installation">Install</a> |
  <a href="#quickstart">Quickstart</a> |
  <a href="#permissions-the-signature-is-the-permission-surface">Permissions</a> |
  <a href="#examples">Examples</a> |
  <a href="https://docs.shepherd-agents.ai/">Docs</a> |
  <a href="#citation">Citation</a>
</p>

**Shepherd** lets you review agent work before it changes your files. Start two
tasks from the same project, inspect their proposals and combine the edits you want.
Close the workspace and open it again. A third task can work from the combined
result while your checkout still contains the original files.

[Try the three-task example](#combine-two-edits-and-keep-working) with local Python
and no provider credentials. For each run you can inspect the trace, read the
proposed files and see which decision changed the workspace.

**Early alpha, fresh projects only.** Start in a new directory. Keep earlier stores and ordinary
files intact. An unsupported schema requires a fresh workspace. No migration is provided.
Shepherd adopts regular files (including executables) in directories. Keep symbolic links and
Git submodules outside the adopted files. Git-ignored untracked files are excluded.

## Installation

Use a virtual environment and CPython 3.11–3.14 for local tasks. Prepared execution requires
CPython 3.12 on ARM64 macOS with Seatbelt or ARM64 Linux with Landlock ABI 7+
(introduced in upstream Linux 6.15). On Linux, run as a non-root user with no active
capabilities. Run the checks below before registering tasks.

```bash
python -m pip install shepherd-ai
```

## Quickstart

For a local task without credentials, a managed workspace or a runtime download, run

```bash
shepherd demo write offline-task > local.py
python local.py
```

You should see `world channel: retained outputs can be inspected before settlement`.
This local task runs with your own privileges.

### Prepared workspace

From a fresh project directory, install the verified interpreter, initialize the workspace and
check the actual runtime assembly and confined imports.

```bash
shepherd runtime install
shepherd init
shepherd doctor
shepherd demo write quickstart > demo.py
python demo.py
shepherd run list
shepherd run changeset --latest
shepherd run changeset --latest --read SHEPHERD_QUICKSTART.txt
```

For an offline installation, pass `--archive PATH` to `shepherd runtime install` with the
matching pinned archive. The installer verifies its digest and can repair a damaged installation.
`shepherd doctor --json` reports which steps failed or remain untested.

The quickstart registers explicit source and uses the deterministic static provider with
advisory placement. It releases the note without changing the checkout. You can still read the
retained bytes.

### Combine two edits and keep working

After `shepherd runtime install`, save the
[continuation example](examples/workspace-handles/continue_after_apply.py)
as `continue_after_apply.py` and run it with the same virtual environment.

```bash
python -I continue_after_apply.py
```

The script creates a temporary project and runs jailed Python tasks. Follow the
run IDs and decisions in its output.

1. Two tasks start from the same files. Select the proposal that adds `A.txt`
   and apply a second proposal that adds `B.txt`. A competing edit to `A.txt`
   is refused. Discard another proposal and check that its file stays out.
2. A fresh Python process reopens the workspace. It reads both accepted files
   and selects a third result, `C.txt`, containing `AB`. The checkout is still
   unchanged.
3. The script previews the update with `vcs-core push --dry-run`, then writes
   the three files with `vcs-core push`. A later task sees the same combined
   state. The script removes the temporary project on exit.

In your own project, review the preview before running `vcs-core push`.
This command updates local files only.

### Inspect an interrupted run

Use `shepherd run list --json` for full run IDs. If execution completed but the coordinator
stopped before retaining the proposal, inspect the run with `shepherd run repair --seal RUN_ID`.
This also works when the task wrote no files. Add `--json` for machine-readable output.
If the command identifies the child you want to discard, repeat with `--cancel` to archive
that child and cancel its run. This cannot settle a retained proposal or recover arbitrary
process failures.

### Optional Claude example

Use a fresh prepared project on macOS ARM64, the Claude CLI and an authorized account.
`shepherd doctor claude` checks local readiness. An explicit `--probe` makes a live request.
Review generated code and expected costs before running the example.

```bash
shepherd demo write agent-task > ../agent_task.py
python ../agent_task.py
shepherd run changeset --latest
```

Inspect the output and use its full run ID with `shepherd run select RUN_ID` to advance
the managed workspace or `shepherd run discard RUN_ID` to decline it. When the managed workspace
has advanced independently, `shepherd run apply RUN_ID` can merge disjoint paths.

## Permissions: the signature is the permission surface

For registered declarations, a parameter annotated with `GitRepo` requests read-write
access. Use `May[GitRepo, ReadOnly]` to request read access. Annotate every parameter
and the return value. In a prepared workspace, register a read-only task with

```python
import shepherd as sp

source = """from shepherd import GitRepo, May, ReadOnly

def review(repo: May[GitRepo, ReadOnly], topic: str) -> str:
    '''Summarize what the README says about the requested topic.'''
"""
with sp.open(".") as workspace:
    workspace.tasks.register_source(
        task_id="docs.review", module="docs_review", source_text=source, entrypoint="review"
    )
```

Run `shepherd task show docs.review` to inspect the grant. Registration records the
declaration without calling an agent.

Assign disjoint roots to named bindings and inspect each change with
`run.changeset(name="backend")`. The supervisor settles the entire proposal once.
A jailed run enforces writable roots through Seatbelt or Landlock. Advisory execution
does not enforce them at the OS boundary. Declare local tasks directly and use only trusted code.
Loading task classes from source text is disabled for local calls, provider responses and cache
restoration. Registration accepts explicit source or a unique import path. Producer attribution
and linked workspace execution are unsupported in this release.

## Examples

The demo scripts above are the Python surface in miniature — checked-in copies
live in [`examples/quickstart/`](https://github.com/shepherd-agents/shepherd/tree/main/examples/quickstart).
The visual-artifact notebooks live in
[`examples/notebooks/visual_artifact/notebooks/`](https://github.com/shepherd-agents/shepherd/tree/main/examples/notebooks/visual_artifact/notebooks)
— launch them with `make notebooks`.

## Development

Use a supported CPython 3.12 host for the prepared checks. From the public checkout run

```bash
uv sync --frozen --all-packages --all-groups --all-extras
uv run shepherd runtime install
uv run pytest integration-tests/test_quickstart_core.py -q
make baseline
```

## Documentation

Full documentation lives at **[docs.shepherd-agents.ai](https://docs.shepherd-agents.ai/)**. In this repository the docs are authored under [`docs/shepherd/`](https://github.com/shepherd-agents/shepherd/tree/main/docs/shepherd), starting with the
[Quickstart guide](https://github.com/shepherd-agents/shepherd/blob/main/docs/shepherd/start/index.md) and
[Concepts](https://github.com/shepherd-agents/shepherd/blob/main/docs/shepherd/concepts/index.md) — tasks, effects, scopes, permissions, and the trace.

## Reproducing Paper Results

The full experiment code — the meta-agent applications and the framework-performance microbenchmarks — lives in a companion repository: **[shepherd-agents/shepherd-experiments](https://github.com/shepherd-agents/shepherd-experiments)**. It bundles the frozen substrate snapshot used for the paper, so the numbers stay reproducible against the exact version that produced them.

## Citation

```bibtex
@misc{yu2026shepherdenablingprogrammablemetaagents,
      title={Shepherd: Enabling Programmable Meta-Agents via Reversible Agentic Execution Traces},
      author={Simon Yu and Derek Chong and Ananjan Nandi and Dilara Soylu and Jiuding Sun and Christopher D Manning and Weiyan Shi},
      year={2026},
      eprint={2605.10913},
      archivePrefix={arXiv},
      primaryClass={cs.AI},
      url={https://arxiv.org/abs/2605.10913},
}
```

## License

This project is licensed under the MIT License — see the [LICENSE](https://github.com/shepherd-agents/shepherd/blob/main/LICENSE) file for details.
