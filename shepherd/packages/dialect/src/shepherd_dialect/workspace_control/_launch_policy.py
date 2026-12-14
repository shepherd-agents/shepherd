"""Validation of the runtime and enforcement policies recorded at launch."""

from __future__ import annotations

from collections.abc import Mapping

_RUNTIME_POLICY_FIELDS = frozenset({"requested", "resolved"})


_RUNTIME_REQUESTED_FIELDS = frozenset({"trace", "provider", "model"})


_RUNTIME_RESERVED_FIELDS = frozenset(
    {
        "budget",
        "budget_seconds",
        "device",
        "max_turns",
        "plan",
        "provider_options",
        "session",
        "timeout",
        "tools",
        "world",
    }
)


_RUNTIME_RESOLVED_FIELDS = frozenset({"provider", "model"})


_V011_RUNTIME_PROVIDERS = frozenset({"claude", "static"})


_EXECUTION_ENFORCEMENT_FIELDS = frozenset(
    {
        "authority_basis",
        "body_refusal",
        "established_monitor",
        "executor_kind",
        "mode",
        "monitor_refusal",
        "monitor_required",
        "prelaunch_refusal",
        "profile",
        "provider",
        "requested_monitor",
    }
)


def _validate_execution_enforcement_policy(value: Mapping[str, object]) -> None:
    _reject_unknown_fields(value, _EXECUTION_ENFORCEMENT_FIELDS, "execution enforcement policy")
    mode = value.get("mode")
    if mode not in {"in_process", "confined_process"}:
        raise ValueError(f"execution enforcement policy mode is unsupported: {mode!r}")
    executor_kind = value.get("executor_kind")
    if executor_kind not in {"in_process", "confined_process"}:
        raise ValueError(f"execution enforcement policy executor_kind is unsupported: {executor_kind!r}")
    _required_str(value, "provider")
    _required_str(value, "profile")
    _required_str(value, "authority_basis")
    monitor_required = value.get("monitor_required")
    if not isinstance(monitor_required, bool):
        raise TypeError("execution enforcement policy monitor_required must be a boolean")
    for field_name in ("requested_monitor", "established_monitor"):
        _require_optional_str(value.get(field_name), f"execution_enforcement.{field_name}")
    for field_name in ("monitor_refusal", "prelaunch_refusal", "body_refusal"):
        raw = value.get(field_name)
        if raw is not None and not isinstance(raw, Mapping):
            raise TypeError(f"execution enforcement policy {field_name} must be an object or null")
    if mode == "in_process":
        if monitor_required or value.get("requested_monitor") is not None:
            raise ValueError("in-process execution enforcement cannot require a monitor")
    elif not monitor_required or value.get("requested_monitor") is None:
        raise ValueError("confined execution enforcement requires a requested monitor")


def _validate_runtime_policy(value: Mapping[str, object]) -> None:
    _reject_unknown_fields(value, _RUNTIME_POLICY_FIELDS, "runtime policy")
    requested = _required_mapping(value, "requested")
    resolved = _required_mapping(value, "resolved")
    requested_provider, requested_model = _validate_runtime_requested_policy(requested)
    resolved_provider, resolved_model = _validate_runtime_resolved_policy(resolved)
    if requested_provider is None:
        if resolved_provider is not None:
            raise ValueError("runtime policy cannot resolve a provider that was not requested")
        if resolved_model is not None:
            raise ValueError("runtime policy cannot resolve a model that was not requested")
        return
    if resolved_provider != requested_provider:
        raise ValueError("runtime policy requested provider must match resolved provider")
    if requested_model is None:
        if resolved_model is not None:
            raise ValueError("runtime policy cannot resolve a model that was not requested")
    elif resolved_model != requested_model:
        raise ValueError("runtime policy requested model must match resolved model")


def _validate_runtime_requested_policy(value: Mapping[str, object]) -> tuple[str | None, str | None]:
    reserved = sorted(set(value) & _RUNTIME_RESERVED_FIELDS)
    if reserved:
        raise ValueError(f"runtime policy requested field(s) reserved for future use: {', '.join(reserved)}")
    _reject_unknown_fields(value, _RUNTIME_REQUESTED_FIELDS, "runtime policy requested")
    trace = value.get("trace")
    if trace is not None and not isinstance(trace, Mapping):
        raise TypeError("runtime policy requested.trace must be an object")
    provider_id = _runtime_provider_payload_id(value.get("provider"), label="runtime policy requested.provider")
    model_name = _runtime_model_payload_name(value.get("model"), label="runtime policy requested.model")
    if model_name is not None and provider_id is None:
        raise ValueError("runtime policy requested.model requires requested.provider")
    if provider_id is not None and provider_id not in _V011_RUNTIME_PROVIDERS:
        raise ValueError(f"runtime policy provider is not supported in v0.1.1: {provider_id!r}")
    return provider_id, model_name


def _validate_runtime_resolved_policy(value: Mapping[str, object]) -> tuple[str | None, str | None]:
    _reject_unknown_fields(value, _RUNTIME_RESOLVED_FIELDS, "runtime policy resolved")
    provider = value.get("provider")
    if provider is None:
        provider_id = None
    elif isinstance(provider, str) and provider:
        provider_id = provider
    else:
        raise ValueError("runtime policy resolved.provider must be a non-empty string")
    model = value.get("model")
    if model is not None and (not isinstance(model, str) or not model):
        raise ValueError("runtime policy resolved.model must be null or a non-empty string")
    if model is not None and provider_id is None:
        raise ValueError("runtime policy resolved.model requires resolved.provider")
    if provider_id is not None and provider_id not in _V011_RUNTIME_PROVIDERS:
        raise ValueError(f"runtime policy resolved provider is not supported in v0.1.1: {provider_id!r}")
    return provider_id, model if isinstance(model, str) else None


def _runtime_provider_payload_id(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be an object")
    _reject_unknown_fields(value, {"id"}, label)
    provider_id = _required_str(value, "id").strip().lower()
    if not provider_id:
        raise ValueError(f"{label}.id must be a non-empty string")
    return provider_id


def _runtime_model_payload_name(value: object, *, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise TypeError(f"{label} must be an object")
    _reject_unknown_fields(value, {"name"}, label)
    return _required_str(value, "name")


def _reject_unknown_fields(value: Mapping[str, object], allowed: set[str] | frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ValueError(f"{label} has unsupported field(s): {', '.join(unknown)}")


def _required_str(value: Mapping[str, object], field_name: str) -> str:
    raw = value.get(field_name)
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"{field_name} must be a non-empty string")
    return raw


def _require_optional_str(value: object, field_name: str) -> None:
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError(f"{field_name} must be null or a non-empty string")


def _required_mapping(value: Mapping[str, object], field_name: str) -> Mapping[str, object]:
    raw = value.get(field_name)
    if not isinstance(raw, Mapping):
        raise TypeError(f"{field_name} must be an object")
    return raw
