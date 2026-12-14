"""Unit tests for programmatic (non-LLM) task execution in containers.

Tests the _run_programmatic_task() function, input serialization in
ContainerDevice, and preflight validation for task_spec-based execution.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from shepherd_core.foundation.protocols.device import ExecutionSpec, TaskSpec
from shepherd_runtime.device.container.preflight import preflight_check_spec
from shepherd_runtime.device.container.task_runner import (
    _run_programmatic_task,
)

# =============================================================================
# Task source fixtures
# =============================================================================

SIMPLE_TASK_SOURCE = """\
@task
class SimpleTask:
    name: str = Input(str)
    greeting: str = Output(str)

    def execute(self):
        self.greeting = f"hello {self.name}"
"""

ASYNC_TASK_SOURCE = """\
@task
class AsyncTask:
    name: str = Input(str)
    greeting: str = Output(str)

    async def execute(self):
        self.greeting = f"async hello {self.name}"
"""

SYNTAX_ERROR_SOURCE = """\
@task
class BrokenTask:
    name: str = Input(
    # missing closing paren
"""

ENUM_OUTPUT_SOURCE = """\
import enum
from typing import Any

class Color(enum.Enum):
    RED = "red"
    GREEN = "green"

@task
class EnumTask:
    color: Any = Output(Any)

    def execute(self):
        self.color = Color.RED
"""

PYDANTIC_OUTPUT_SOURCE = """\
from pydantic import BaseModel
from typing import Any

class Info(BaseModel):
    x: int
    y: str

@task
class PydanticTask:
    info: Any = Output(Any)

    def execute(self):
        self.info = Info(x=42, y="hello")
"""

PRIMITIVE_OUTPUT_SOURCE = """\
@task
class PrimitiveTask:
    count: int = Output(int)
    label: str = Output(str)

    def execute(self):
        self.count = 7
        self.label = "done"
"""

# =============================================================================
# Helpers
# =============================================================================

WRITE_OUTPUT_PATH = "shepherd_runtime.device.container.io_protocol.write_output"
WRITE_ERROR_PATH = "shepherd_runtime.device.container.programmatic_execution.write_error"


def _make_task_spec(
    source: str,
    task_inputs: dict[str, Any] | None = None,
    output_fields: list[str] | None = None,
    is_async: bool = False,
) -> dict[str, Any]:
    return {
        "task_source": source,
        "task_imports": [],
        "task_inputs": task_inputs or {},
        "output_fields": output_fields or [],
        "context_fields": {},
        "is_async": is_async,
    }


# =============================================================================
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [
        SIMPLE_TASK_SOURCE,
        ASYNC_TASK_SOURCE,
        SYNTAX_ERROR_SOURCE,
        ENUM_OUTPUT_SOURCE,
        PYDANTIC_OUTPUT_SOURCE,
        PRIMITIVE_OUTPUT_SOURCE,
    ],
)
async def test_runner_refuses_source_before_dispatch(source):
    spec = _make_task_spec(source, is_async=source == ASYNC_TASK_SOURCE)
    with patch(WRITE_OUTPUT_PATH) as output, patch(WRITE_ERROR_PATH) as error:
        await _run_programmatic_task(spec, contexts={})
    output.assert_not_called()
    error.assert_called_once()
    assert "class reconstruction is disabled" in error.call_args.args[0]


class TestInputSerializationContainerDevice:
    """Verify TaskSpec serialization into input_data dict."""

    def test_task_spec_serialization_structure(self):
        ts = TaskSpec(
            task_source="@task\nclass T:\n    pass",
            task_class_name="T",
            task_imports=("import os",),
            task_inputs={"x": 1},
            output_fields=("result",),
            context_fields={"ws": "workspace"},
            is_async=True,
        )
        spec = ExecutionSpec(
            prompt="",
            provider_config={},
            tools=["Read"],
            task_spec=ts,
        )

        # Reproduce the serialization logic from ContainerDevice.execute()
        input_data: dict[str, Any] = {
            "prompt": spec.prompt,
            "provider_config": dict(spec.provider_config),
            "tools": list(spec.tools) if spec.tools else None,
            "output_format": dict(spec.output_format) if spec.output_format else None,
        }
        if spec.task_spec is not None:
            t = spec.task_spec
            input_data["task_spec"] = {
                "task_source": t.task_source,
                "task_class_name": t.task_class_name,
                "task_imports": list(t.task_imports),
                "task_inputs": dict(t.task_inputs),
                "output_fields": list(t.output_fields),
                "context_fields": dict(t.context_fields),
                "is_async": t.is_async,
            }

        ts_dict = input_data["task_spec"]
        assert ts_dict["task_source"] == ts.task_source
        assert ts_dict["task_class_name"] == "T"
        assert ts_dict["task_imports"] == ["import os"]
        assert ts_dict["task_inputs"] == {"x": 1}
        assert ts_dict["output_fields"] == ["result"]
        assert ts_dict["context_fields"] == {"ws": "workspace"}
        assert ts_dict["is_async"] is True


# =============================================================================
# 8. Preflight validation
# =============================================================================


class TestPreflightCheckSpec:
    """preflight_check_spec with various task_spec / prompt combinations."""

    def test_task_spec_valid_source_refused(self):
        spec = ExecutionSpec(
            prompt="",
            provider_config={},
            task_spec=TaskSpec(
                task_source="@task\nclass T:\n    pass",
                task_class_name="T",
                task_imports=(),
                task_inputs={},
                output_fields=(),
                context_fields={},
            ),
        )
        result = preflight_check_spec(spec)
        assert not result.is_ok
        assert "class reconstruction is disabled" in result.errors[0]

    def test_task_spec_empty_source_error(self):
        spec = ExecutionSpec(
            prompt="",
            provider_config={},
            task_spec=TaskSpec(
                task_source="",
                task_class_name="T",
                task_imports=(),
                task_inputs={},
                output_fields=(),
                context_fields={},
            ),
        )
        result = preflight_check_spec(spec)
        assert not result.is_ok
        assert any("task_source" in e for e in result.errors)

    def test_no_task_spec_empty_prompt_error(self):
        spec = ExecutionSpec(
            prompt="",
            provider_config={},
            task_spec=None,
        )
        result = preflight_check_spec(spec)
        assert not result.is_ok
        assert any("prompt" in e for e in result.errors)

    def test_no_task_spec_valid_prompt_and_config_ok(self):
        spec = ExecutionSpec(
            prompt="Do something",
            provider_config={"provider_type": "mock"},
            task_spec=None,
        )
        result = preflight_check_spec(spec)
        assert result.is_ok
