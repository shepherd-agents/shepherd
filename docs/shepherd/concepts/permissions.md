# Permissions

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. A repository parameter declares access to a bound root.*

Read the signature before running a registered task.

| Parameter | Request |
| --- | --- |
| `repo: GitRepo` | Read and write the bound repository. |
| `repo: May[GitRepo, ReadOnly]` | Read the bound repository. |
| `repo: May[GitRepo, ReadWrite]` | Explicitly request read and write access. |
| An ordinary value named `repo` | The name alone grants no repository access. |

For one repository, pass `repo=workspace.git_repo()`. For multiple
repositories, bind disjoint roots with `workspace.bind` and pass the handles
by parameter name in `bindings`. Each grant covers the whole bound root.
Neither nested roots nor path-specific grants are supported.

A jailed [placement](placements.md) enforces writable roots at the OS
boundary. Advisory execution gives no such OS guarantee. Check the declared
grants with `shepherd task show TASK_ID` and the run's enforcement evidence
with `shepherd run show --latest`.

Inspect a named change with `run.changeset(name="backend")`. Settlement
covers all bindings of the retained output. See the
[worked example](../guides/grant-repo-access.md).
