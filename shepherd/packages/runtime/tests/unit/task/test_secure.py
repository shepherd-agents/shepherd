"""No caller, policy or source shape enables legacy class reconstruction."""

import pytest
from shepherd_runtime.task.secure import SecurityError, secure_reconstruct_task_class

# =============================================================================
# Test Fixtures - Legitimate Task Patterns
# =============================================================================

SIMPLE_TASK = '''
@task
class SimpleTask(BaseModel):
    """A simple task."""
    query: Input(str)
    answer: Output(str)
'''

TASK_WITH_EXECUTE = '''
@task
class TaskWithExecute(BaseModel):
    """A task with custom execute."""
    x: Input(int)
    doubled: Output(int)

    def execute(self):
        self.doubled = self.x * 2
'''

TASK_WITH_COMPLEX_TYPES = '''
@task
class TaskWithComplexTypes(BaseModel):
    """Task with complex type annotations."""
    items: Input(list[str])
    config: Input(dict[str, int])
    result: Output(Optional[str])
'''

TASK_WITH_HELPER_METHODS = '''
@task
class TaskWithHelpers(BaseModel):
    """Task with private helper methods."""
    x: Input(int)
    y: Input(int)
    result: Output(int)

    def execute(self):
        self.result = self._compute_sum()

    def _compute_sum(self) -> int:
        return self.x + self.y
'''

TASK_WITH_DEFAULTS = '''
@task
class TaskWithDefaults(BaseModel):
    """Task with default values."""
    query: Input(str)
    max_results: Input(int) = 10
    include_metadata: Input(bool) = False
    results: Output(list[str])
'''


# =============================================================================
# Test Fixtures - Malicious Patterns
# =============================================================================

IMPORT_OS = """
import os
@task
class MaliciousTask(BaseModel):
    cmd: Input(str)
    result: Output(str)
"""

IMPORT_SUBPROCESS = """
import subprocess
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

EXEC_ESCAPE = """
@task
class MaliciousTask(BaseModel):
    code: Input(str)
    result: Output(str)

    def execute(self):
        exec(self.code)
"""

DUNDER_ACCESS = """
@task
class MaliciousTask(BaseModel):
    result: Output(str)

    def execute(self):
        self.result = self.__class__.__bases__[0].__subclasses__()
"""

OPEN_FILE = """
@task
class MaliciousTask(BaseModel):
    path: Input(str)
    content: Output(str)

    def execute(self):
        with open(self.path) as f:
            self.content = f.read()
"""

BUILTINS_ESCAPE = """
@task
class MaliciousTask(BaseModel):
    result: Output(str)

    def execute(self):
        import builtins
        self.result = builtins.open("/etc/passwd").read()
"""

GETATTR_ESCAPE = """
@task
class MaliciousTask(BaseModel):
    result: Output(str)

    def execute(self):
        self.result = getattr(self, "__class__").__bases__
"""


# =============================================================================


@pytest.mark.parametrize(
    "source",
    [
        SIMPLE_TASK,
        TASK_WITH_EXECUTE,
        TASK_WITH_COMPLEX_TYPES,
        TASK_WITH_HELPER_METHODS,
        TASK_WITH_DEFAULTS,
        IMPORT_OS,
        IMPORT_SUBPROCESS,
        EVAL_ESCAPE,
        EXEC_ESCAPE,
        DUNDER_ACCESS,
        OPEN_FILE,
        BUILTINS_ESCAPE,
        GETATTR_ESCAPE,
        "",
        "   ",
        "class Plain: pass",
        "def broken(",
        SIMPLE_TASK * 2,
    ],
)
def test_disabled_before_compilation(source):
    with pytest.raises(SecurityError, match="class reconstruction is disabled"):
        secure_reconstruct_task_class(source, allowed_imports=frozenset({"typing"}), extra_namespace={"Alias": str})


def test_provider_and_cached_class_sources_never_reach_local_loader(monkeypatch):
    from shepherd_runtime.task import output

    def forbidden(*args, **kwargs):
        pytest.fail("the source loader must never be reached")

    monkeypatch.setattr("shepherd_runtime.task.secure.secure_reconstruct_task_class", forbidden)
    with pytest.raises(SecurityError, match="class reconstruction is disabled"):
        output.rehydrate_task_source(SIMPLE_TASK)
