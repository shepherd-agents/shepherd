"""Pure failed-command origin projection, extracted from the coordinator facade."""

from __future__ import annotations


def failed_command_origin(operation_id: str, command_metadata: dict[str, object]) -> dict[str, object] | None:
    """Retain only exact process status facts from a failed command."""
    status = command_metadata.get("status")
    if status in (None, "success"):
        return None
    origin: dict[str, object] = {
        "operation_id": operation_id,
        "exit_code": None,
        "signal": None,
    }
    exit_code = command_metadata.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        origin["exit_code"] = exit_code
    signal = command_metadata.get("signal")
    if isinstance(signal, int) and not isinstance(signal, bool):
        origin["signal"] = signal
    return origin
