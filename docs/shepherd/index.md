---
hide:
  - navigation
  - toc
---

<!--
> Page status: release-ready
> Source state: checked-example
> Applies to: Shepherd v0.4.0
> Owner: Shepherd maintainers
> Validation: docs/_src/shepherd/quickstart/test_world_hero.py
-->

<div class="shp-hero" markdown>

# Review agent work before it changes your files

Two tasks can start from the same files. Review their edits, keep both and
reopen the workspace. A third task can read the combined result before you
change a single file in your checkout.

[Get started](start/index.md){ .md-button .md-button--primary }
[Try two edits and a restart](start/index.md#combine-two-edits){ .md-button }

</div>

!!! warning "Early alpha"
    Start 0.4.0 in a fresh project. Preserve older stores and ordinary files.
    APIs and persisted formats may change. See the [release scope](roadmap.md)
    for supported hosts and current limitations.

Try a proposal with Git and CPython 3.11–3.14 on Apple Silicon or
glibc Linux (x86-64 or ARM64). The [quickstart](start/index.md) uses your own text.
It runs offline after installation and needs no worker or model account.

```python title="demo.py"
--8<-- "quickstart/world_hero.py:hero"
```

Review the proposed bytes, then choose whether to keep them. You can also
[delegate an edit to Claude](concepts/tasks.md#delegate-to-claude) or
[run Python in a worker](guides/grant-repo-access.md) on supported hosts.

## Find your path

<div class="grid cards" markdown>

-   :material-rocket-launch:{ .lg .middle } **Bring your own edit**

    ---

    Read the selected files, propose an edit and inspect the result before
    making a decision.

    [:octicons-arrow-right-24: Getting started](start/index.md)

-   :material-shield-key:{ .lg .middle } **Set permissions**

    ---

    Give a jailed task read access to documentation and write access to a
    separate code directory.

    [:octicons-arrow-right-24: Grant repository access](guides/grant-repo-access.md)

-   :material-map:{ .lg .middle } **Continue after review**

    ---

    Compare proposals, merge disjoint edits and preview a checkout update.

    [:octicons-arrow-right-24: Runs and decisions](concepts/runs.md)

</div>
