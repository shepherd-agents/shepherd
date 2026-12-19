"""Projection of recorded Codex SDK payloads into dialect provider events."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from shepherd_dialect.provider_capabilities import canonical_tool_payload
from shepherd_dialect.provider_runtime import (
    MODEL_CALL,
    MODEL_TURN,
    TOOL_CALL_COMPLETED,
    TOOL_CALL_STARTED,
    ProviderEvent,
    ProviderInvocationResult,
    digest_jsonable,
    redacted_text_payload,
)


def codex_provider_result_from_payload(
    raw: Mapping[str, Any],
    *,
    provider_id: str,
    invocation_id: str,
    model: str,
    sequence_start: int = 0,
) -> ProviderInvocationResult:
    """Convert a recorded Codex SDK payload to native provider events."""
    final_response = str(raw.get("finalResponse") or raw.get("final_response") or "")
    # Presence-based key fallback (2132 Bug-2): `or`-chaining made a present-but-empty
    # camelCase payload fall through to the snake_case key. The present key wins;
    # non-mapping values still coerce to {} via the guard below.
    structured_output = raw.get("structuredOutput")
    if structured_output is None:
        structured_output = raw.get("structured_output")
    structured_output = dict(structured_output) if isinstance(structured_output, Mapping) else {}
    usage = raw.get("usage") if isinstance(raw.get("usage"), Mapping) else {}
    items = raw.get("items") if isinstance(raw.get("items"), list) else []
    codex_items = [dict(item) for item in items if isinstance(item, Mapping)]
    events = _codex_items_to_provider_events(
        codex_items,
        provider_id=provider_id,
        invocation_id=invocation_id,
        model=model,
        sequence_start=sequence_start,
    )
    next_sequence = sequence_start + len(events)
    if final_response or usage:
        events = (
            *events,
            ProviderEvent(
                kind=MODEL_CALL,
                provider_id=provider_id,
                invocation_id=invocation_id,
                sequence=next_sequence,
                event_id=f"{invocation_id}:model-call:{next_sequence}",
                model=model,
                payload={
                    "usage": dict(usage),
                    "item_count": len(codex_items),
                    **redacted_text_payload(final_response, field="output_text"),
                },
            ),
        )
        next_sequence += 1
    if final_response:
        events = (
            *events,
            ProviderEvent(
                kind=MODEL_TURN,
                provider_id=provider_id,
                invocation_id=invocation_id,
                sequence=next_sequence,
                event_id=f"{invocation_id}:model-turn:{next_sequence}",
                model=model,
                payload=redacted_text_payload(final_response, field="text"),
            ),
        )
    return ProviderInvocationResult(
        output_text=final_response,
        structured_output=structured_output,
        session_id=str(raw.get("threadId") or raw.get("thread_id") or "") or None,
        usage=dict(usage),
        events=events,
        metadata={
            "model": model,
            "item_count": len(codex_items),
            "sandbox_mode": str(raw.get("sandboxMode") or raw.get("sandbox_mode") or ""),
            "network_access_enabled": bool(raw.get("networkAccessEnabled", False)),
        },
    )


def _codex_items_to_provider_events(
    items: list[dict[str, Any]],
    *,
    provider_id: str,
    invocation_id: str,
    model: str,
    sequence_start: int,
) -> tuple[ProviderEvent, ...]:
    events: list[ProviderEvent] = []
    sequence = sequence_start
    for index, item in enumerate(items, start=1):
        tool = _codex_tool_from_item(item, fallback_id=f"codex-item-{index}")
        if tool is None:
            continue
        tool_call_id, tool_name, params, success, output = tool
        events.append(
            ProviderEvent(
                kind=TOOL_CALL_STARTED,
                provider_id=provider_id,
                invocation_id=invocation_id,
                sequence=sequence,
                event_id=f"{invocation_id}:tool-start:{sequence}",
                model=model,
                tool_call_id=tool_call_id,
                payload={
                    **canonical_tool_payload(tool_name),
                    "params_digest": digest_jsonable(params),
                },
            )
        )
        sequence += 1
        events.append(
            ProviderEvent(
                kind=TOOL_CALL_COMPLETED,
                provider_id=provider_id,
                invocation_id=invocation_id,
                sequence=sequence,
                event_id=f"{invocation_id}:tool-complete:{sequence}",
                model=model,
                tool_call_id=tool_call_id,
                payload={
                    **canonical_tool_payload(tool_name),
                    "success": success,
                    **redacted_text_payload(output, field="output"),
                },
            )
        )
        sequence += 1
    return tuple(events)


def _codex_tool_from_item(
    item: Mapping[str, Any],
    *,
    fallback_id: str,
) -> tuple[str, str, dict[str, Any], bool, str] | None:
    item_type = item.get("type")
    tool_call_id = str(item.get("id") or fallback_id)
    if item_type == "command_execution":
        status = str(item.get("status") or "")
        exit_code = item.get("exit_code")
        return (
            tool_call_id,
            "Bash",
            {"command": str(item.get("command") or "")},
            status == "completed" and (exit_code is None or exit_code == 0),
            str(item.get("aggregated_output") or ""),
        )
    if item_type == "mcp_tool_call":
        server = str(item.get("server") or "mcp")
        tool = str(item.get("tool") or "tool")
        error = item.get("error")
        return (
            tool_call_id,
            f"mcp__{server}__{tool}",
            {"arguments": item.get("arguments")},
            item.get("status") == "completed" and error is None,
            _json_output(item.get("result") if error is None else error),
        )
    if item_type == "web_search":
        return (
            tool_call_id,
            "WebSearch",
            {"query": str(item.get("query") or "")},
            True,
            "",
        )
    if item_type == "file_change":
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        return (
            tool_call_id,
            "FileChange",
            {"changes": changes},
            item.get("status") == "completed",
            _json_output({"changes": changes, "status": item.get("status")}),
        )
    return None


def _json_output(value: object) -> str:
    try:
        return json.dumps(value, sort_keys=True, default=repr)
    except TypeError:
        return repr(value)


__all__ = ["codex_provider_result_from_payload"]
