# Quickstart examples

Use Git and CPython 3.11 through 3.14 in a fresh directory. Save the demo before
initialization. Inspect the retained note, then use the printed run ID to select
or discard it.

```sh
shepherd demo write quickstart > demo.py
shepherd init
shepherd doctor
python demo.py
shepherd run changeset --latest --read SHEPHERD_QUICKSTART.txt
```

Save the workspace ID and run ID together. A run shows its original snapshot.
Selection changes the input to later work. Close the session and use
`vcs-core push --dry-run` to preview physical changes before `vcs-core push`.
Each edit replaces one non-executable regular file in an existing directory
with up to 1 MiB of UTF-8 text, without NUL bytes. The editor cannot delete
files or change their permissions. See [two alternatives and a pinned edit](../../README.md#compare-two-proposals).

Run `python offline_task.py` for a separate trusted local example. The optional
Claude scripts make live requests. Read [the platform requirements](../../README.md#installation)
and review the code first.
