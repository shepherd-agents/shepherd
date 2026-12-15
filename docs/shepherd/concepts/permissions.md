# Permissions

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. A repository parameter declares access to a bound root.*

Your application obtains a `GitRepo` handle from `ws.git_repo()` or
`ws.bind(...)`. An agent declaration describes the repository it needs.
A managed Python body receives a `TaskRepo` with methods for reading and
writing files. The grant rules apply to both kinds of task.

| Agent parameter | Python worker parameter | Access requested |
| --- | --- | --- |
| `repo: GitRepo` | `repo: TaskRepo` | Read and write the bound root. |
| `repo: May[GitRepo, ReadOnly]` | `repo: May[TaskRepo, ReadOnly]` | Read the bound root. |
| `repo: May[GitRepo, ReadWrite]` | `repo: May[TaskRepo, ReadWrite]` | Explicitly request read and write access. |

A parameter named `repo` without a repository type grants no access.
Check the resolved grants with `shepherd task show TASK_REF`.

For a single repository, pass `repo=ws.git_repo()`. For a Python task with
multiple repositories, bind disjoint directories with `ws.bind` and pass
the handles by parameter name in `bindings`. Each grant covers a whole root.
Nested roots and path-specific grants are unsupported. The managed Claude
route accepts a single repository.

A jailed [placement](placements.md) enforces writable roots at the OS
boundary. Check the run's evidence with `shepherd run show RUN_ID`.
Inspect a specific binding with `run.changeset(name="backend")`.
Settlement covers all bindings of the retained output. See the
[worked example](../guides/grant-repo-access.md).
