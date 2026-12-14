"""Tests for the transform-owned reconstruction facade."""

from __future__ import annotations

import sys

import pytest
from pydantic import BaseModel
from shepherd_runtime.task.authoring import Input, Output, task
from shepherd_transform.source import (
    ReconstructionError,
    ReconstructionResult,
    extract_task_source,
    reconstruct_task,
    reconstruct_task_class,
    try_reconstruct_task_class,
)

SIMPLE_TASK = '''
@task
class SimpleTask(BaseModel):
    """A simple task."""
    query: Input(str)
    answer: Output(str)
'''

IMPORT_OS = """
import os
@task
class MaliciousTask(BaseModel):
    cmd: Input(str)
    result: Output(str)
"""

EVAL_ESCAPE = """
@task
class MaliciousTask(BaseModel):
    code: Input(str)
    result: Output(str)

    def execute(self):
        self.result = eval(self.code)
"""


class TestReconstructionResult:
    """Test ReconstructionResult dataclass."""

    def test_success_result(self) -> None:
        result = ReconstructionResult(success=True, task_class=type)
        assert result.success is True
        assert result.task_class is type
        assert result.error is None
        assert result.error_type is None

    def test_error_result(self) -> None:
        result = ReconstructionResult(
            success=False,
            error="Test error",
            error_type="TEST_ERROR",
        )
        assert result.success is False
        assert result.task_class is None
        assert result.error == "Test error"
        assert result.error_type == "TEST_ERROR"


@task
class RoundTripSimpleTask(BaseModel):
    """A simple task for reconstruction round-trips."""

    query: Input(str)
    answer: Output(str)


@task
class TaskWithExecute(BaseModel):
    """A task with custom execute method."""

    x: Input(int)
    doubled: Output(int)

    def execute(self):
        self.doubled = self.x * 2


@task
class TaskWithHelpers(BaseModel):
    """A task with helper methods."""

    numbers: Input(list[int])
    stats: Output(dict[str, float])

    def execute(self):
        self.stats = {
            "sum": self._compute_sum(),
            "mean": self._compute_mean(),
        }

    def _compute_sum(self) -> float:
        return float(sum(self.numbers))

    def _compute_mean(self) -> float:
        return self._compute_sum() / len(self.numbers) if self.numbers else 0.0


@pytest.mark.parametrize("task_class", [RoundTripSimpleTask, TaskWithExecute, TaskWithHelpers])
@pytest.mark.parametrize("validate", [True, False])
def test_extraction_is_inert_and_class_loading_is_disabled(task_class, validate):
    source = extract_task_source(task_class)
    assert task_class.__name__ in source
    before = set(sys.modules)
    with pytest.raises(ReconstructionError, match="class reconstruction is disabled") as info:
        reconstruct_task_class(source, validate=validate)
    assert info.value.error_type == "CLASS_RECONSTRUCTION_DISABLED"
    assert not any(name.startswith("shepherd_reconstructed_") for name in set(sys.modules) - before)


@pytest.mark.parametrize("source", [SIMPLE_TASK, IMPORT_OS, EVAL_ESCAPE, "def broken(", "class Plain: pass"])
def test_attempted_class_reconstruction_is_an_explicit_refusal(source):
    result = try_reconstruct_task_class(source, allowed_imports=frozenset({"typing"}))
    assert not result.success
    assert result.task_class is None
    assert result.error_type == "SECURITY_ERROR"
    assert "class reconstruction is disabled" in result.error


@pytest.mark.parametrize("validate", [False, True])
@pytest.mark.parametrize("imports", [None, ["class Placeholder: pass"], ["import math; value = 1"]])
def test_callable_reconstruction_rejects_mixed_source_and_non_imports(validate, imports):
    source = "@task\ndef proposal():\n    pass\n"
    if imports is None:
        source += "    class Placeholder: pass\n"
    with pytest.raises(ReconstructionError) as caught:
        reconstruct_task(source, imports=imports, validate=validate)
    assert caught.value.error_type == ("CLASS_RECONSTRUCTION_DISABLED" if imports is None else "INVALID_IMPORT")
