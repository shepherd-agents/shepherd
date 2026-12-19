# Scenarios

These historical workflows include class-based tasks and live provider calls.
Legacy class reconstruction is disabled. Use these scripts for migration
reference. Start new projects with the [public examples](../../../examples/README.md).

## Available Scenarios

| Scenario | Status | Description | Key Concepts |
|----------|--------|-------------|--------------|
| `simple_tasks.py` | legacy-class-form | Basic task patterns | Input/Output |
| `fix_bug.py` | legacy-class-form | Writable bug-fix demonstration | WorkspaceRef, Context |
| `review_code.py` | legacy-class-form | Read-only review demonstration | Structured outputs |
| `readonly_analysis.py` | legacy-class-form | Read-only analysis | WorkspaceRef (read-only) |
| `combined_chaining.py` | legacy-class-form | Advanced continuity demo | SessionState, WorkspaceRef, chaining |

## Reviewing older runs

Read the final `Outcome` section to distinguish a completed script from
evidence of edits, findings or continuity across tasks. For the current
workflow, see [Runs](../../../docs/shepherd/concepts/runs.md).
