r"""IPC protocol types for vcs-core session daemon.

Minimal JSON-over-Unix-socket protocol. One connection per
request-response, then close.

Client sends:  {"method": "<name>", "params": {<key>: <value>, ...}}\\n
Server sends:  {"ok": true, "result": {<key>: <value>, ...}}\\n
          or:  {"ok": false, "error": "<message>"}\\n
"""

from __future__ import annotations

import errno
import json
import socket
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable

SESSION_INFO_FILE = "session.json"
SESSION_SOCKET = "session.sock"
SESSION_LOG = "session.log"

_RECV_BUFSIZE = 65536

JsonObject = dict[str, object]


class SessionRequest(TypedDict):
    method: str
    params: JsonObject


class SessionOkResponse(TypedDict):
    ok: Literal[True]
    result: JsonObject


class SessionErrorResponse(TypedDict):
    ok: Literal[False]
    error: str


SessionResponse = SessionOkResponse | SessionErrorResponse


class _SocketLike(Protocol):
    def connect(self, address: str) -> None: ...

    def sendall(self, data: bytes) -> None: ...

    def shutdown(self, how: int) -> None: ...

    def recv(self, bufsize: int) -> bytes: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class SessionInfo:
    """Persisted session metadata written by the daemon."""

    pid: int
    socket_path: str
    mount_path: str
    workspace: str
    started_at: float
    daemon_instance_id: str | None = None
    process_start: str | None = None

    def parameters(self, params: JsonObject | None = None) -> JsonObject:
        """Bind each request to the observed daemon, including after a fast restart."""
        if self.process_start is None or self.daemon_instance_id is None:
            return params or {}
        return {**(params or {}), "_expected_daemon": self.daemon_instance_id}


def write_session_info(repo_path: str, info: SessionInfo) -> None:
    """Write session.json atomically."""
    from vcs_core._posix_primitives import publish_bytes

    publish_bytes(Path(repo_path) / SESSION_INFO_FILE, json.dumps(asdict(info), indent=2).encode())


def read_session_info(repo_path: str) -> SessionInfo | None:
    """Read session.json, return None if missing or malformed."""
    from vcs_core._posix_primitives import read_owned_file

    path = Path(repo_path) / SESSION_INFO_FILE
    try:
        info = SessionInfo(**json.loads(read_owned_file(path, maximum=65536)))
    except (FileNotFoundError, ValueError, TypeError):
        return None
    if (
        type(info.pid) is not int
        or not 0 < info.pid < 2**31
        or not all(isinstance(value, str) for value in (info.workspace, info.socket_path, info.mount_path))
        or not isinstance(info.started_at, (int, float))
        or (info.daemon_instance_id is not None and not isinstance(info.daemon_instance_id, str))
        or (info.process_start is not None and not isinstance(info.process_start, str))
    ):
        return None
    return info


def remove_session_info(repo_path: str) -> None:
    """Remove session.json if it exists."""
    path = Path(repo_path) / SESSION_INFO_FILE
    with suppress(FileNotFoundError):
        path.unlink()


def session_owner_gone(info: SessionInfo) -> bool:
    """Reclaim only a dead, zombie or provably recycled process identity."""
    from vcs_core._lock import _holder_is_gone, _LockHolder

    return _holder_is_gone(_LockHolder(info.pid, info.process_start, 0))


def is_session_alive(repo_path: str) -> bool:
    """Treat an uncertain owner as active. Never follow a recycled PID."""
    info = read_session_info(repo_path)
    return info is not None and not session_owner_gone(info)


def _open_ipc_socket() -> socket.socket:
    return socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)


def send_request(
    socket_path: str,
    method: str,
    params: JsonObject | None = None,
    *,
    socket_factory: Callable[[], _SocketLike] | None = None,
) -> SessionResponse:
    """Send a single IPC request and return the response.

    Connects to the Unix domain socket, sends the request as a
    JSON line, reads the response line, and closes. Raises
    ConnectionError if the daemon is unreachable.
    """
    request: SessionRequest = {"method": method, "params": params or {}}
    payload = json.dumps(request) + "\n"

    sock = _open_ipc_socket() if socket_factory is None else socket_factory()
    try:
        try:
            sock.connect(socket_path)
            sock.sendall(payload.encode())
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError as exc:
                if exc.errno != errno.ENOTCONN:
                    raise

            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(_RECV_BUFSIZE)
                if not chunk:
                    break
                chunks.append(chunk)
        except OSError as exc:
            msg = f"Could not reach session daemon at {socket_path}: {exc}"
            raise ConnectionError(msg) from exc

        raw = b"".join(chunks).decode().strip()
        if not raw:
            msg = "Empty response from session daemon."
            raise ConnectionError(msg)
        return _decode_session_response(json.loads(raw))
    finally:
        sock.close()


def _decode_session_response(response: object) -> SessionResponse:
    if not isinstance(response, dict):
        msg = "Invalid response from session daemon: expected JSON object."
        raise ConnectionError(msg)
    ok = response.get("ok")
    if ok is True:
        return {
            "ok": True,
            "result": _require_json_object(response.get("result", {}), context="session result"),
        }
    if ok is False:
        error = response.get("error", "Unknown error")
        return {"ok": False, "error": str(error)}
    msg = "Invalid response from session daemon: missing boolean 'ok' field."
    raise ConnectionError(msg)


def _require_json_object(value: object, *, context: str) -> JsonObject:
    if isinstance(value, dict):
        return cast("JsonObject", value)
    msg = f"Invalid {context} from session daemon: expected JSON object."
    raise ConnectionError(msg)
