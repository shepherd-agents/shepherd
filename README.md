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

[Try the three-task example](#combine-two-edits-and-keep-working) without a worker
or provider credentials. For each run you can inspect the trace, read the
proposed files and see which decision changed the workspace.

**Early alpha, fresh projects only.** Start in a new directory. Keep earlier stores and ordinary
files intact. An unsupported schema requires a fresh workspace. No migration is provided.
Shepherd adopts regular files (including executables) in directories. Keep symbolic links and
Git submodules outside the adopted files. Git-ignored untracked files are excluded.

## Installation

Use Git and CPython 3.11 through 3.14. Install Shepherd into a virtual environment
outside the project you want to manage.

```bash
python -m pip install shepherd-ai
```

| What you want to do | Where it runs | Setup |
| --- | --- | --- |
| Propose text, register instructions, inspect and combine results | Apple Silicon, Linux ARM64 and x86-64 with glibc | Git and Python |
| Delegate to the Claude CLI | Apple Silicon | Signed-in CLI and Seatbelt |
| Run Python task files | Apple Silicon or Linux ARM64 with glibc | Verified worker and native confinement |

Linux Python tasks require Landlock ABI 7 or later, available in upstream Linux
6.15. Use a non-root user with no active capabilities. The portable workflow
needs no special mounts, worker or account. Windows and Intel Macs are outside
this release's support matrix.

## Quickstart

Start in an empty directory. Save the demo before initialization so it becomes
part of your starting snapshot.

```bash
shepherd demo write quickstart > demo.py
shepherd init
shepherd doctor
python demo.py
shepherd run changeset --latest --read SHEPHERD_QUICKSTART.txt
```

The script prints a run ID, changed paths, the proposed note and commands to keep
or discard it. You can inspect the note after the process exits. Your ordinary
files stay unchanged. Here is the same operation in Python.

```python
import shepherd as sp

with sp.open(".") as ws:
    repo = ws.git_repo()
    run = ws.propose(repo=repo, path="NOTE.txt", text="Reviewed before checkout.\n")
    print(run.run_ref, run.output().changed_paths, run.output().read_text("NOTE.txt"))
```

Use the printed ID in `shepherd run select RUN_ID` to keep a proposal in the managed
workspace. To decline it, use `shepherd run discard RUN_ID`. After selection,
review the update before writing it to the local checkout.

```bash
vcs-core push --dry-run
vcs-core push
```

These commands operate locally. If you edit an adopted file such as `demo.py`,
inspect the physical edit before introducing it to the selected workspace.

```python
import shepherd as sp

with sp.open(".") as ws:
    local = ws.propose_local(repo=ws.git_repo(), path="demo.py")
    print(local.run_ref, local.output().changed_paths)
```

Review and select this proposal too. Resolve overlapping edits first. Checkout
protects local changes and refuses to overwrite unexpected files.

### Combine two edits and keep working

Save the [continuation example](examples/workspace-handles/continue_after_apply.py)
and run `python -I continue_after_apply.py`. It creates a temporary project and
uses no model. Two proposals start at one snapshot. Select A and apply B to merge
disjoint edits. A conflicting proposal is refused. A fresh process then reads both
accepted files, proposes C and previews checkout. A final run verifies the
combined result after checkout.

Use `ws.read_text` to read the selected snapshot. A retained output continues to
describe its own proposal even after a merge. If you already use an editor or
model client, pass it only the selected text you choose to share.

```python
from collections.abc import Callable

import shepherd as sp


def propose_readme(edit: Callable[[str], str]) -> str:
    with sp.open(".") as ws:
        repo = ws.git_repo()
        original = ws.read_text(repo=repo, path="README.md")
        revised = edit(original)
        run = ws.propose(repo=repo, path="README.md", text=revised)
        return run.run_ref
```

The caller chooses the path and runs the editor. Shepherd records a caller-supplied
edit. It does not confine the editor or send your files to a service. Use one regular,
non-executable text file in an existing directory per proposal. Reads and proposals
accept up to 1 MiB of UTF-8 without NUL bytes. Shepherd retains project snapshots,
task definitions, arguments and run history locally. Keep secrets out of them.

### Delegate to Claude

On a supported host, run `shepherd doctor claude` to check local prerequisites.
Running the following script makes a live request. Save it before initializing
a new project containing a README.

```python
import shepherd as sp

@sp.agent
def improve_readme(repo: sp.GitRepo, goal: str) -> None:
    """Improve README.md to meet the goal. Preserve existing factual claims."""
    ...

with sp.open(".") as ws:
    edit = ws.tasks.register(improve_readme)
    run = edit.run(repo=ws.git_repo(), goal="Explain the offline demo", runtime={"provider": "claude"})
    print(run.run_ref, run.output().changed_paths)
```

The decorator describes instructions in a trusted application file. Use
`sp.AgentSpec` to construct the same declaration directly in a notebook or REPL.
Registration makes no provider calls. The Claude route needs one repository and a
native jail. Its network and credential restrictions are advisory. Review the
project and the provider's access before starting a run.

### Run managed Python

Write the implementation in `tasks.py` before initializing the example project.

```python
import shepherd as sp

def format_docs(repo: sp.TaskRepo) -> None:
    data = repo.read("README.md")
    repo.write("README.md", data.rstrip() + b"\n")
```

Run `shepherd runtime install` once and `shepherd doctor python` to check the worker.
An offline install accepts `shepherd runtime install --archive PATH` with the pinned
archive for the target. The worker runs CPython 3.12.13 with its standard library
and the Shepherd task types. Third-party packages installed on the client are
unavailable in the worker.

```python
import shepherd as sp

with sp.open(".") as ws:
    formatter = ws.tasks.register("tasks:format_docs")
    run = formatter.run(repo=ws.git_repo())
    print(run.run_ref, run.output().changed_paths)
```

Use `ws.tasks.register_file("tasks.py", entrypoint="format_docs")` for an explicit
file, including under isolated Python. Use `register_source` for generated Python.
Shepherd captures a single file and prepares it in isolation. A repeated registration
reuses an identical active version. A changed definition needs an explicit update
against the active base version. The returned handle continues to run its exact version.

For a separate local example using trusted Python and `@sp.task`, run
`shepherd demo write offline-task | python -`. No managed workspace is needed.

### Inspect an interrupted run

Use `shepherd run list --json` to find the full run ID. If a process stopped
while saving a proposal, inspect it before deciding what to do.

```bash
shepherd run repair --seal RUN_ID
```

- If Shepherd reports a **retained proposal**, finish recording the result with
  `shepherd run repair --seal RUN_ID --resume`. This restores the original
  execution and trace for review. It never runs the task again, selects the
  proposal or writes to your checkout. Inspect it with `shepherd run changeset RUN_ID`.
- If it identifies an **unsealed child** or **staged text** you want to abandon,
  use `shepherd run repair --seal RUN_ID --cancel`. Cancellation refuses to
  discard a retained proposal.

You can repeat an interrupted repair with the same ID. Add `--json` for
machine-readable output. If opening the project reports an interrupted seal
lifecycle, run `vcs-core activate --recover-lifecycle resume` first. Recovery
requires verifiable ownership. It cannot resume a partially executed task.

## Permissions: the signature is the permission surface

For registered declarations, a parameter annotated with `GitRepo` requests read-write
access. Use `May[GitRepo, ReadOnly]` to request read access. Annotate every parameter
and the return value. Register a read-only agent in any initialized workspace.

```python
import shepherd as sp

review = sp.AgentSpec(
    name="review",
    instructions="Inspect the README and summarize concerns.",
    parameters={"repo": sp.May[sp.GitRepo, sp.ReadOnly]},
)
with sp.open(".") as ws:
    task = ws.tasks.register(review)
    print(task.task_ref)
```

Run `shepherd task show review` to inspect the grant. A bare repository
parameter grants write access. An explicit read-only grant limits the worker.
For Python tasks you can give each repository its own grant.

Assign disjoint roots to named bindings and inspect each change with
`run.changeset(name="backend")`. The supervisor settles the entire proposal once.
A jailed run enforces writable roots through Seatbelt or Landlock. Advisory execution
does not enforce them at the OS boundary. Declare local tasks directly and use only trusted code.
Loading task classes from source text is disabled for local calls, provider responses and cache
restoration. Producer attribution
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
