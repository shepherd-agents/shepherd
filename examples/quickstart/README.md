# Quickstart examples

Use Git and CPython 3.11 through 3.14 in a fresh directory. Save the demo before
initialization. Inspect the retained note, then use the printed run ID to select
or discard it.

```sh
shepherd demo write quickstart > demo.py
shepherd init
shepherd doctor
python demo.py
shepherd run changeset --latest
```

Run `python offline_task.py` for a separate trusted local example. The optional
Claude scripts make live requests. Read [the platform requirements](../../README.md#installation)
and review the code first.
