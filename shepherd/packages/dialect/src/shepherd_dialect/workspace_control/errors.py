"""Shared workspace-control exceptions."""


class WorkspaceControlError(RuntimeError):
    """Raised when the workspace-control facade cannot complete an operation."""


class TaskNotFoundError(WorkspaceControlError):
    """Raised when a task ref cannot be resolved from the task library."""


class TaskRegistrationError(WorkspaceControlError):
    """Raised when a task source cannot be registered."""


class RunStartError(WorkspaceControlError):
    """Raised when a run cannot be started or recorded."""
