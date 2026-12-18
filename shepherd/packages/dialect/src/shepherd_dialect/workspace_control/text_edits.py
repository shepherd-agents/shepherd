"""Bounded UTF-8 edits over selected snapshots, with run-owned content custody."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from shepherd_runtime.nucleus import GitRepo
from vcs_core.spi import RawFilePut

from shepherd_dialect.workspace_control.edit_source import FROM_CHECKOUT, EditSource
from shepherd_dialect.workspace_control.errors import WorkspaceControlError
from shepherd_dialect.workspace_control.gitrepo_handles import selected_workspace_git_repo
from shepherd_dialect.workspace_control.ledger_contracts import RUN_ARGS, RUN_LEDGER_BINDING, RUN_RECORDS

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from vcs_core.runtime_api import VcsCore, WorkspaceFileInput

    from shepherd_dialect.workspace_control.run_handles import WorkspaceRun
    from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace

MAX_TEXT_BYTES = 1024 * 1024
CONTENT_SCHEMA = "shepherd.workspace_control.text_input.v1"


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _decode(data: bytes) -> str:
    if len(data) > MAX_TEXT_BYTES:
        raise ValueError(f"text exceeds {MAX_TEXT_BYTES} UTF-8 bytes")
    if b"\0" in data:
        raise ValueError("binary data containing NUL is unsupported")
    return data.decode("utf-8")


def _source(mg: VcsCore, repo: GitRepo, path: str, *, writable: bool, local: bool = False) -> WorkspaceFileInput:
    if type(repo) is not GitRepo or repo.binding != "workspace":
        raise WorkspaceControlError("file access requires a selected workspace GitRepo")
    if "read" not in repo.authority or (writable and "write" not in repo.authority):
        raise WorkspaceControlError("insufficient GitRepo authority for file access")
    return mg.read_workspace_input(
        path,
        maximum=MAX_TEXT_BYTES,
        basis=(repo.binding, repo.basis.store_id, repo.basis.resource_id, repo.basis.head),
        writable=writable,
        local=local,
    )


def read_text(mg: VcsCore, *, repo: GitRepo, path: str) -> str:
    """Read the selected bytes, without consulting either a retained sibling or disk."""
    source = _source(mg, repo, path, writable=False)
    if source.selected is None:
        raise FileNotFoundError(f"file {path!r} absent from selected workspace")
    return _decode(source.selected)


def staging_path(run_ref: str) -> str:
    """Each running row owns exactly one temporary binary entry in the same revision."""
    return "pending-text/" + hashlib.sha256(run_ref.encode()).hexdigest()


@dataclass
class TextEdit:
    """Single-use translation of an explicit static call into a checked file operation."""

    _mg: VcsCore = field(repr=False)
    _source: WorkspaceFileInput
    _data: bytes = field(repr=False)
    _run_ref: str | None = field(default=None, init=False)

    @property
    def checkout(self) -> WorkspaceFileInput | None:
        return self._source if self._source.local is not None else None

    @property
    def path(self) -> str:
        return self._source.path

    @property
    def byte_length(self) -> int:
        return len(self._data)

    @property
    def content_digest(self) -> str:
        return _digest(self._data)

    @property
    def changed(self) -> bool:
        return self._source.selected != self._data

    def descriptor(self) -> dict[str, object]:
        """Only this bounded descriptor enters the JSON arguments and event path."""
        previous = self._source.selected
        binding, store, resource, head = self._source.basis
        return {
            "output_path": self.path,
            "content": {
                "schema": CONTENT_SCHEMA,
                "origin": "checkout" if self._source.local is not None else "caller",
                "basis": {"binding": binding, "store_id": store, "resource_id": resource, "head": head},
                "previous_digest": _digest(previous) if previous is not None else None,
                "content_digest": self.content_digest,
                "byte_length": self.byte_length,
                "changed": self.changed,
            },
        }

    def stage(self, run_ref: str) -> RawFilePut:
        """The ledger publishes this entry and the owning run atomically."""
        if self._run_ref is not None:
            raise ValueError("text input already assigned to a run")
        self._run_ref = run_ref
        return RawFilePut(staging_path(run_ref), self._data)

    def _verified_bytes(self) -> bytes:
        from shepherd_dialect.workspace_control.run_ledger import canonical_digest

        run_ref = self._run_ref
        if run_ref is None:
            raise ValueError("text input has no owning run")
        with self._mg.read_binding_snapshot((RUN_LEDGER_BINDING,)) as snapshot:
            row = snapshot.read_json_entry(RUN_LEDGER_BINDING, RUN_RECORDS.entry_path_for_key(run_ref))
            if not row or row.get("status") != "running" or row.get("run_ref") != run_ref:
                raise ValueError("text input requires the exact running owner")
            args_ref = row.get("args_ref")
            if not isinstance(args_ref, str):
                raise TypeError("text input owner has no arguments")
            args = snapshot.read_json_entry(RUN_LEDGER_BINDING, RUN_ARGS.entry_path_for_key(args_ref))
            payload = args.get("payload") if args else None
            if (
                not args
                or args.get("run_ref") != run_ref
                or args.get("args_ref") != args_ref
                or not isinstance(payload, dict)
                or canonical_digest(payload) != row.get("args_digest")
                or canonical_digest({key: payload.get(key) for key in self.descriptor()})
                != canonical_digest(self.descriptor())
            ):
                raise ValueError("text input descriptor changed after admission")
            data = snapshot.read_raw_entry(RUN_LEDGER_BINDING, "data/" + staging_path(run_ref), maximum=MAX_TEXT_BYTES)
        if _digest(data) != self.content_digest or len(data) != self.byte_length:
            raise ValueError("staged bytes disagree with the admitted digest or length")
        return data

    def input_text(self) -> str:
        """Supply verified bytes only on stdin to an explicitly confined writer."""
        return _decode(self._verified_bytes())

    def command(self, root: Path) -> list[str]:
        return self._source.command(self._mg, root, self.content_digest)

    def write(self, root: Path) -> bool:
        self._source.write(self._mg, root, self._verified_bytes())
        return self.changed

    def verify(self, root: Path) -> bool:
        self._source.verify(self._mg, root, self._verified_bytes())
        return self.changed


@dataclass(frozen=True)
class _LocalText:
    """Internal handoff of a local observation, rechecked before run admission."""

    data: bytes = field(repr=False)


def prepare_text(mg: VcsCore, args: Mapping[str, object], *, repo: GitRepo | None = None) -> TextEdit:
    """Convert text outside the scalar task codec, preserving byte-level identity."""
    if set(args) != {"output_path", "output_text"} or type(args["output_path"]) is not str:
        raise ValueError("static writer requires output_path and output_text")
    value = args["output_text"]
    if type(value) is not str and type(value) is not _LocalText:
        raise ValueError("output_text must be a string")
    if repo is None:
        repo = selected_workspace_git_repo(mg)
    source = _source(mg, repo, args["output_path"], writable=True, local=isinstance(value, _LocalText))
    if source.selected is not None:
        _decode(source.selected)
    if isinstance(value, _LocalText):
        if source.local != value.data:
            raise ValueError("local file changed during admission")
        data = value.data
    else:
        if len(value) > MAX_TEXT_BYTES:
            raise ValueError(f"text exceeds {MAX_TEXT_BYTES} UTF-8 bytes")
        data = value.encode("utf-8")
    _decode(data)
    return TextEdit(mg, source, data)


def edit(ws: ShepherdWorkspace, *, repo: GitRepo, path: str, value: str | EditSource) -> WorkspaceRun:
    """Validate before registration, then use ordinary task admission and retention."""
    from shepherd_dialect.workspace_control.agent_spec import writer_spec

    supplied: str | _LocalText
    if value is FROM_CHECKOUT:
        physical = _source(ws.mg, repo, path, writable=True, local=True).local
        assert physical is not None
        supplied = _LocalText(physical)
    elif type(value) is str:
        supplied = value
    else:
        raise TypeError("edit value must be a text string or sp.FROM_CHECKOUT")
    args = {"output_path": path, "output_text": supplied}
    prepare_text(ws.mg, args, repo=repo)
    task = ws.tasks._register_writer(writer_spec())
    return task.run(repo=repo, args=args, placement="advisory", runtime={"provider": "static"})
