"""Pure input metadata shared between core inference and runtime task authoring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, TypeVar

T = TypeVar("T")


class _InferMarker:
    """Metadata marker indicating a field can be inferred from context."""

    def __call__(self, typ: type[T]) -> type[T]:
        """Wrap a type as inferable: ``Infer(str)`` -> ``Annotated[str, _InferMarker()]``."""
        return Annotated[typ, _InferMarker()]  # type: ignore[return-value]

    def __repr__(self) -> str:
        return "Infer"


Infer = _InferMarker()


@dataclass(frozen=True, kw_only=True)
class InputMarker:
    """Pure task-input metadata; consumers interpret description and inference policy."""

    description: str = ""
    infer: bool = False


class Input:
    """Mark a task input with ``Input[T]`` or ``Input(T, infer=True)``."""

    def __class_getitem__(cls, typ: type[T]) -> type[T]:
        """Bracket syntax: ``Input[str]``."""
        return Annotated[typ, InputMarker()]  # type: ignore[return-value]

    def __new__(cls, typ: type[T], *, infer: bool = False) -> type[T]:  # type: ignore[misc]
        """Call syntax: ``Input(str)``."""
        return Annotated[typ, InputMarker(infer=infer)]  # type: ignore[return-value]


__all__ = ["Infer", "Input", "InputMarker", "_InferMarker"]
