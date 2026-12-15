# Documentation checks

From the public repository root, use Python 3.11+ and uv.

```bash
python docs/_system/run.py check --regen
```

Review the generated API pages, symbol snapshot and CLI page. The command checks
public membership, examples, both strict site builds and rendered page membership.
The reviewer build includes unpublished prototypes and must stay local.

## Verify a release installation

Install the candidate bundle in a fresh virtual environment. Set the
absolute path to its interpreter. On a portable host without a worker,
compare the CLI help and run the public quickstart and declaration examples
in separate subprocesses.

```bash
export SHEPHERD_DOCS_PYTHON="$VIRTUAL_ENV/bin/python"
python docs/_system/run.py check --portable-only
```

For full release checks, use a host that can run the Python worker. This
also executes the jailed grants example. You can omit the portable-only
invocation on this host.

```bash
shepherd runtime install
python docs/_system/run.py check
```

A docs-only check without `SHEPHERD_DOCS_PYTHON` can skip installed examples.
The prototype shim tests alone do not qualify a release.

When help changes, capture it from that same installation and review the diff.

```bash
python docs/_system/scripts/gen_cli_reference.py --capture
python docs/_system/run.py check --regen
```
