# Quickstart examples

Install `shepherd-ai` in a fresh virtual environment. Run `python offline_task.py` for a
local string result without a provider. From a fresh project directory on a prepared host,
use CPython 3.12 and run `shepherd runtime install`, `shepherd init` and `shepherd doctor`.
Then generate the deterministic example with `shepherd demo write quickstart > demo.py`.
Run `python demo.py` and inspect the released note with `shepherd run changeset --latest`.

The optional Claude examples make live requests. Review them before use.
[Installation and platform requirements](../../README.md#installation) apply.
