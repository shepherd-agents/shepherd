"""Bring a deliberate edit to the driver into the same review flow."""

# --8<-- [start:local]
import shepherd as sp

with sp.open(".") as ws:
    run = ws.edit("demo.py", sp.FROM_CHECKOUT)
    print(run.run_ref)
    print(run.changed_paths)
# --8<-- [end:local]
