# Citation checker archive

This directory preserves the Shepherd 0.3.1 experiment and its results.
Shepherd 0.4.0 excludes this application from the workspace and distribution.
It provides no checker command, plugin or install extra. See the
[0.3.1 documentation](https://github.com/shepherd-agents/shepherd/blob/v0.3.1/shepherd/extras/citation-checker/README.md)
for the original environment and instructions.

The experiment checked bibliographic identity and metadata. It did not
evaluate whether a paper supports a claim.

```mermaid
flowchart LR
    A[Extract references] --> B[Collect evidence]
    B --> C{Match supplied claims}
    C -->|Complete match| E[Validate and build report]
    C -->|Needs judgment| D[Review difficult batches]
    D --> E
```

## Historical report format

Reports contain original citations, field findings, source links and supported
BibTeX corrections. Missing evidence remains uncertain. Complete exact matches
bypass Opus; a real identifier alone cannot verify incorrect title/author metadata.
The evidence adapters retain complete source records behind bounded previews.

Artifacts include `manifest.json`, `citations.json`, `evidence/`, `routing.json`,
`jobs/`, `report.json`, `report.md`, `corrections.bib`, `task-trace.json` and
`task-graph.json`. The task trace records the actual parent/stage execution; the
graph links reviewer batch stages to their retained jailed Shepherd runs. Each
run freezes its package source, dependencies, input hashes and initial evidence.
Completed results survive partial session failures. Existing receipts are reused.

## Historical evidence

- [Evaluation tools and measured results](evaluation/README.md) document the
  development selection. The recorded run scored 116/140, counting one
  unfinished citation as a failure.
- The [original candidate](docs/original-candidate/README.md) preserves the
  initial task and report.
- The [validation scope](docs/VALIDATION.md) describes checks for the older release.
