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

Run a task in Python, inspect its proposed edits, then choose which results
later tasks should see. Your checkout can wait until you approve the changes.

[Get started](start/index.md){ .md-button .md-button--primary }

</div>

!!! warning "Early alpha"
    Start 0.4.0 in a fresh project. Preserve older stores and ordinary files.
    APIs and persisted formats may change. See the [release scope](roadmap.md)
    for supported hosts and current limitations.

The example below runs in a [prepared workspace](start/index.md#prepare-a-workspace).
A deterministic provider writes a note. You read the note and release the output
without changing the managed workspace or your checkout.

```python title="hero.py"
--8<-- "quickstart/world_hero.py:hero"
```

## Find your path

<div class="grid cards" markdown>

-   :material-rocket-launch:{ .lg .middle } **Try a local task**

    ---

    Print a release note without credentials, a managed workspace or a
    runtime download.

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
