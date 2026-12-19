"""Python file-handle write capture, independent of carrier allocation and restoration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Self

from vcs_core.types import posix_to_git_mode

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core._patch_manager import PatchManager
    from vcs_core.substrates import FilesystemSubstrate


class _TrackedFileHandle:
    def __init__(
        self,
        handle: Any,
        *,
        manager: PatchManager,
        substrate: FilesystemSubstrate,
        rel_path: str,
        resolved_path: Path,
        always_record: bool,
    ) -> None:
        self._handle = handle
        self._manager = manager
        self._substrate = substrate
        self._rel_path = rel_path
        self._resolved_path = resolved_path
        self._always_record = always_record
        self._dirty = False
        self._recorded = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)

    def __iter__(self) -> Any:
        return iter(self._handle)

    def __enter__(self) -> Self:
        self._handle.__enter__()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> Any:
        result = self._handle.__exit__(exc_type, exc_val, exc_tb)
        self._record_if_needed()
        return result

    def write(self, data: Any) -> Any:
        self._dirty = True
        return self._handle.write(data)

    def writelines(self, lines: Any) -> Any:
        self._dirty = True
        return self._handle.writelines(lines)

    def truncate(self, size: int | None = None) -> int:
        self._dirty = True
        if size is None:
            return int(self._handle.truncate())
        return int(self._handle.truncate(size))

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()
        self._record_if_needed()

    def _record_if_needed(self) -> None:
        if self._recorded or not (self._always_record or self._dirty):
            return
        self._recorded = True
        if not self._resolved_path.exists() or not self._resolved_path.is_file():
            return
        with self._manager.guard():
            content = self._resolved_path.read_bytes()
            file_stat = self._resolved_path.stat()
        params: dict[str, Any] = {"path": self._rel_path, "content": content}
        mode = posix_to_git_mode(file_stat.st_mode)
        if mode != 0o100644:
            params["mode"] = mode
        self._manager.record_performed_event(
            self._substrate,
            "write",
            params,
        )
