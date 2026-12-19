"""The complete Shepherd import surface of a managed Python worker."""

from typing import Annotated as May

from shepherd_runtime.nucleus.handles import GitRepo

from shepherd_dialect.workspace_control._grant_values import GitRepoGrant, ReadOnly, ReadWrite, TaskRepo
from shepherd_dialect.workspace_control._worker_target import verify_worker_target

# Installed verbatim at packages/shepherd/__init__.py and workspace_control/__init__.py.
# The host never calls this probe. The confined primer imports the guest facade.
if __name__ == "shepherd":
    verify_worker_target()

__all__ = ["GitRepo", "GitRepoGrant", "May", "ReadOnly", "ReadWrite", "TaskRepo"]
