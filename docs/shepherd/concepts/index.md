# Concepts

> Page status: release-ready
> Source state: shipped-source
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_system/scripts/check_shepherd_docs.py

*Concept. Follow one proposed edit from a task declaration to your checkout.*

Imagine a task that writes a release note. You want to see the text first,
then let a second task check it before either task changes your files.

| Question | Where to look |
| --- | --- |
| How do I declare the work? | [Tasks](tasks.md) covers instructions, Python workers and local calls. |
| Can it write in this directory? | [Permissions](permissions.md) covers signature grants and named bindings. |
| What enforces the grant? | [Placements](placements.md) separates advisory execution from OS confinement. |
| What changed? | [Effects](effects.md) explains what survives as a proposed edit. |
| How can the next task see it? | [Runs](runs.md) covers inspection, settlement and checkout. |

Try the [quickstart](../start/index.md) for the first note, then
[grant a task repository access](../guides/grant-repo-access.md) to run a
jailed task with two bindings.
