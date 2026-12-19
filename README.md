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
Shepherd adopts regular files (including executables) in directories as a one-shot baseline at
`shepherd init` and does not automatically follow subsequent `git checkout` or `git pull` branch
switches (use `sp.FROM_CHECKOUT` for individual local edits, or start a fresh workspace after
switching branches). Keep symbolic links and Git submodules outside the adopted files.
Git-ignored untracked files are excluded.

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

The demo leaves a proposed note for you to review. It prints the full workspace ID,
checkout path, run ID, changed paths, preview and commands to keep or discard the
note. Save the two IDs together outside the project. Here is the essential Python.

```python
import shepherd as sp

with sp.open(".") as ws:
    run = ws.edit("NOTE.txt", "Reviewed before checkout.\n")
    print(ws.ref.id, ws.workspace_path, run.run_ref)
    print(run.changed_paths, run.read_text("NOTE.txt"))
```

The **run snapshot** holds the proposed file. The **selection** is what
`ws.read_text(path)` and later tasks see. The **checkout** contains the ordinary
files on disk. To keep the demo note, run `shepherd run select RUN_ID` using its
full printed ID. To decline it instead, use `shepherd run discard RUN_ID`.

To review that same decision after restarting, save this as `review.py` outside
the project and pass the full IDs to `python /path/to/review.py WORKSPACE_ID RUN_ID`
from the project root.

```python
import sys
import shepherd as sp

workspace_id, run_id = sys.argv[1:]
with sp.open(".", activate=False) as ws:
    if ws.ref.id != workspace_id:
        raise ValueError("Open the original workspace before looking up this run")
    run = ws.runs[run_id]
    print(run.status, run.output_state, run.changed_paths)
```

After selection, `run.status == "retained"` describes the recorded attempt and
`run.output_state == "selected"` reports the decision. A second decision is
refused. The CLI shows the same distinction in `shepherd run show RUN_ID`
and `shepherd run outputs RUN_ID`. Close the session before previewing and writing the selection to the
checkout. These commands operate locally and leave Git staging to you.

```bash
vcs-core push --dry-run
vcs-core push
```

### Compare two proposals

In a **second empty directory**, create the initial settings before adoption.

```bash
printf '%s\n' '{"theme":"light","language":"fr"}' > settings.json
shepherd init
```

Run the following Python in that directory. A drops the language preference.
B keeps French, so this example deliberately chooses B.

```python
import shepherd as sp

path = "settings.json"
with sp.open(".") as ws:
    a = ws.edit(path, '{"theme":"dark"}')
    b = ws.edit(path, '{"theme":"dark","language":"fr"}')
    print(a.read_json(path), b.read_json(path))
    print(ws.read_json(path))  # light, French
    b.select()
    a.discard()
    print(ws.read_json(path))  # dark, French
```

**Pin a read and its edit to the same selection** when using an external editor.
Pass one `repo` to both calls. If another decision changes the selected files
before submission, the edit fails. Re-read and recompute before retrying.

```python
from collections.abc import Callable

import shepherd as sp


def edit_settings(editor: Callable[[str], str]) -> tuple[str, str]:
    with sp.open(".") as ws:
        base = ws.git_repo()
        original = ws.read_text("settings.json", repo=base)
        revised = editor(original)
        run = ws.edit("settings.json", revised, repo=base)
        return ws.ref.id, run.run_ref
```

Without `repo=`, Shepherd takes the complete replacement against the selection
at submission time. You decide what text to share with the editor and where it
runs. Keep secrets out of retained files, arguments and task definitions.

### Capture a local edit

After editing `demo.py` in the first project, use `sp.FROM_CHECKOUT` to take
its exact local bytes into a reviewable run. A literal `"checkout"` is ordinary
replacement text.

```python
import shepherd as sp

with sp.open(".") as ws:
    local = ws.edit("demo.py", sp.FROM_CHECKOUT)
    print(ws.ref.id, local.run_ref, local.changed_paths)
    print(local.read_text("demo.py"))
```

Each edit handles one new or existing non-executable regular file in an
**existing selected directory**, up to 1 MiB of UTF-8 without NUL bytes.
The editor cannot create directories, delete files or change permissions.
Shepherd preserves ordinary modes `0600`, `0644`, `0700` and `0755` during
checkout. Executables can be read, but are outside this editor.

If you select the captured version and edit it again before checkout, recapture
and push can both refuse. Save the newer work outside the project first. Verify
the workspace ID and review the selected run with
`shepherd run changeset RUN_ID --read demo.py`. If you want to complete that
checkout, return the file to the exact reviewed bytes, preview and push.
Reinstate your saved work, then capture it from the new selection.

### Combine two edits and keep working

Save the [continuation example](examples/workspace-handles/continue_after_apply.py)
and run `python -I continue_after_apply.py`. It creates a temporary project and
uses no model. Two proposals start at one snapshot. `a.select()` takes A while
its original parent is current. `b.apply()` merges B's disjoint changes.
An overlap leaves the decision open. `release()` relinquishes a proposal and
`discard()` records a discard. Each action spends the same single decision.
Use `run.output()` to inspect its settlement receipt.

Consider a price of 100. One run changes the price to 120 while a sibling
copies the earlier price to a new quote file. Selecting the price and applying
the quote succeeds because the paths differ. The selection now contains a
price of 120 and a quote of 100. The sibling still reads 100 for both files.
For a current quote, recompute against the new selection and use `select()`.
A disjoint merge cannot check what your editor read.

### Find a lost checkout

Initialization saves local history independently of the Git working tree.
Keep an initialized checkout at its original path: renaming or moving the directory (`mv`)
breaks its verified attachment, leaving it detached until restored elsewhere.
Removing the project leaves selected files, runs and undecided proposals in
that history. For a detached workspace on this host, inspect its full ID and
restore to a new, nonexistent directory.

```bash
shepherd workspace list
shepherd workspace info WORKSPACE_ID
shepherd workspace restore WORKSPACE_ID NEW_DIRECTORY
```

If the original checkout is lost during a **partial ordinary push**, verification
may require that exact checkout. Both restore and deletion can remain blocked.
Retiring an unused or lost **restore attempt** cannot redirect an ordinary push.

The restored selection has a fresh Git repository, empty index and no commits.
Git may hide restored files matching ignore rules. Check `git status --ignored`
and review which files to stage. Restore cannot recover uncaptured local edits,
old Git history or a removed installation.

If a branch switch removed or replaced just the project subdirectory, preserve
any new contents and inspect the old workspace by ID. Only after verifying
the loss inside the original Git worktree, confirm the exact attachment with
`shepherd workspace restore WORKSPACE_ID NEW_DIRECTORY --retire-attachment ATTACHMENT_ID`.
Use a fresh destination. Reopen there and compare
`ws.ref.id` before using a saved run ID. A new workspace at the old path has
its own history. `shepherd workspace delete WORKSPACE_ID` requests confirmation
before permanently disposing of the saved workspace.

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
    print(ws.ref.id, run.run_ref, run.changed_paths)
    print(run.read_text("README.md"))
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
    print(ws.ref.id, run.run_ref, run.changed_paths)
    print(run.read_text("README.md"))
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
machine-readable output. If you lost the checkout, inspect from another
directory using `shepherd run repair --workspace WORKSPACE_ID --seal RUN_ID`.
Follow the reported remedy with the same two IDs. A verified handoff can
finish publication without a checkout. Recovery cannot resume a partially
executed task.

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
A jailed run enforces writable roots through Seatbelt or Landlock. On macOS,
Seatbelt also denies the worker read access to the private history under
`VCS_CORE_HOME`. On Linux, the Landlock policy limits writes. A worker can
still read files accessible to your user account, including local history.
Advisory execution gives no OS enforcement. Declare local tasks directly
and use only trusted code.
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
