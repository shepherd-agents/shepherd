"""Compare complete JSON replacements in a disposable project."""

# --8<-- [start:settings]
import shepherd as sp

path = "settings.json"
with sp.open(".") as ws:
    a = ws.edit(path, '{"theme":"dark"}')
    b = ws.edit(path, '{"theme":"dark","language":"fr"}')
    print(a.read_json(path), b.read_json(path))
    print(ws.read_json(path))
    b.select()
    a.discard()
    print(ws.read_json(path))
# --8<-- [end:settings]
