"""Portable syntax of durable workspace IDs. Valid IDs confer no authority."""

from __future__ import annotations

import re


def validate_workspace_id(value: object) -> str:
    """Accept a complete opaque ID with no coercion or shorthand."""
    if type(value) is not str or re.fullmatch("ws-[0-9a-f]{32}", value) is None:
        raise ValueError("expected a full workspace ID (ws- followed by 32 lowercase hexadecimal digits)")
    return value
