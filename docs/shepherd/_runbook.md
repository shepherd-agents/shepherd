# Documentation checks

From the public repository root, use Python 3.11+ and uv.

```bash
python docs/_system/run.py check --regen
```

Review the generated API pages, symbol snapshot and CLI page. The command checks
public membership, examples, both strict site builds and rendered page membership.
The reviewer build includes unpublished prototypes and must stay local.

## Verify a release installation

Use a fresh virtual environment with the candidate bundle installed. On a
supported host, prepare its interpreter layer with `shepherd runtime install`.
Set the absolute path to the environment's interpreter before running the gates.

```bash
export SHEPHERD_DOCS_PYTHON="$VIRTUAL_ENV/bin/python"
python docs/_system/run.py check
```

This compares CLI help with installed commands and runs the public quickstart
and grants examples in isolated subprocesses. A docs-only check can skip these
tests. The prototype shim tests alone do not qualify a release.

When help changes, capture it from that same installation and review the diff.

```bash
python docs/_system/scripts/gen_cli_reference.py --capture
python docs/_system/run.py check --regen
```
