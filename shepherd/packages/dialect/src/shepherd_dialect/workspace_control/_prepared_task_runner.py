"""Captured-runtime entrypoint for one prepared task call."""

from __future__ import annotations

import importlib
import json
import sys
import traceback
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from shepherd_dialect.workspace_control.task_values import TaskValue, decode_call

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control._grant_values import TaskRepo


_REQUEST_SCHEMA = "shepherd.prepared_task_execution.v2"
_RESULT_SCHEMA = "shepherd.prepared_task_result.v1"


@dataclass(frozen=True)
class _GitRepo:
    root: Path
    writable: bool
    binding: str

    @property
    def authority(self) -> frozenset[str]:
        """Observe the issued handle grant, never the task's scalar ceiling."""
        return frozenset({"read", "write"} if self.writable else {"read"})

    def read(self, path: str) -> bytes:
        return (self.root / _relative(path)).read_bytes()

    def write(self, path: str, content: bytes, *, mode: int = 0o100644) -> _GitRepo:
        if not self.writable:
            raise PermissionError("GitRepo.write is not permitted by the admitted grant")
        if type(content) is not bytes or type(mode) is not int:
            raise TypeError("GitRepo.write requires exact bytes and integer mode")
        target = self.root / _relative(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(mode)
        return self


def main() -> int:
    try:
        if len(sys.argv) != 2:
            raise ValueError("prepared task runner requires one request path")
        request = json.loads(Path(sys.argv[1]).read_bytes())
        if type(request) is not dict or set(request) != {
            "schema",
            "import_paths",
            "entrypoint",
            "call",
            "handles",
        }:
            raise ValueError("invalid prepared execution request")
        if request["schema"] != _REQUEST_SCHEMA:
            raise ValueError("unsupported prepared execution request")
        paths = request["import_paths"]
        if type(paths) is not list or any(type(path) is not str for path in paths):
            raise ValueError("prepared execution import paths must be exact strings")
        sys.path[:] = paths
        entrypoint = request["entrypoint"]
        if type(entrypoint) is not dict or set(entrypoint) != {"module", "qualname"}:
            raise ValueError("invalid prepared execution entrypoint")
        module = importlib.import_module(entrypoint["module"])
        function: Any = module
        for part in entrypoint["qualname"].split("."):
            if part == "<locals>":
                raise ValueError("prepared task cannot name a local declaration")
            function = getattr(function, part)
        if not callable(function):
            raise TypeError("prepared task entrypoint is not callable")
        args, kwargs = decode_call(json.dumps(request["call"], sort_keys=True, separators=(",", ":")).encode())
        handles = request["handles"]
        if type(handles) is not list:
            raise ValueError("prepared execution handles must be an array")
        positional = list(args)
        injected: set[int | str] = set()
        for item in handles:
            if type(item) is not dict or set(item) != {"parameter", "slot", "root", "writable", "binding"}:
                raise ValueError("invalid prepared execution handle")
            name, root, writable = item["parameter"], item["root"], item["writable"]
            if type(name) is not str or type(root) is not str or type(writable) is not bool:
                raise ValueError("invalid or colliding prepared execution handle")
            binding = item["binding"]
            if type(binding) is not str or not binding:
                raise ValueError("prepared execution handle requires an exact binding name")
            slot = item["slot"]
            if type(slot) not in {int, str} or slot in injected:
                raise ValueError("invalid or duplicate handle slot")
            injected.add(slot)
            handle: TaskRepo = _GitRepo(Path(root), writable, binding)
            if type(slot) is int:
                if not 0 <= slot < len(positional) or positional[slot] is not None:
                    raise ValueError("invalid positional handle slot")
                positional[slot] = handle
            elif slot != name or slot not in kwargs or kwargs[slot] is not None:
                raise ValueError("invalid keyword handle slot")
            else:
                kwargs[slot] = handle
        result = function(*positional, **kwargs)
        value = TaskValue.from_value(result)
        sys.stdout.buffer.write(
            json.dumps(
                {"schema": _RESULT_SCHEMA, "status": "ok", "value": value.to_json()},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        )
        return 0
    except BaseException as exc:  # noqa: BLE001 - sealed child diagnostic
        sys.stderr.write(
            json.dumps(
                {
                    "schema": _RESULT_SCHEMA,
                    "status": "error",
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "traceback": "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                },
                sort_keys=True,
            )
            + "\n"
        )
        return 2


def _relative(value: object) -> PurePosixPath:
    if type(value) is not str:
        raise TypeError("GitRepo path must be a string")
    path = PurePosixPath(value)
    if value in {"", ".", ".."} or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("GitRepo path must be relative and normalized")
    return path


if __name__ == "__main__":
    raise SystemExit(main())
