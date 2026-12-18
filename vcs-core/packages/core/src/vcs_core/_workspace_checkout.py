"""Physical preconditions for selected outputs originating in a local checkout.

The execution request owns the observation while the child is retained. Only
a successful selection or application publishes it to the parent's lineage.
Materialization freezes outstanding observations with the exact target, so
repair never consults a newer workspace or an already released child.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pygit2

from vcs_core import _regular_file
from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._operation_projection import project_pointer_history
from vcs_core._substrate_tree_read import read_substrate_workspace_file
from vcs_core.git_store import read_effect_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from vcs_core._vcscore_seal import ValidatedRetainedWorkspace
    from vcs_core._world_types import WorldCommit
    from vcs_core.store import Store


@dataclass(frozen=True)
class CheckoutRequirement:
    """The bytes and Git mode observed by a local, non-executable file writer."""

    path: str
    digest: str
    permissions: int
    attachment_id: str | None

    def to_json(self) -> dict[str, object]:
        return {
            "path": self.path,
            "digest": self.digest,
            "mode": int(pygit2.GIT_FILEMODE_BLOB),
            "permissions": self.permissions,
            "attachment_id": self.attachment_id,
        }

    @classmethod
    def parse(cls, value: object) -> CheckoutRequirement:
        if isinstance(value, dict):
            path, digest = value.get("path"), value.get("digest")
            permissions = value.get("permissions")
            attachment = value.get("attachment_id")
            if (
                isinstance(path, str)
                and isinstance(digest, str)
                and type(permissions) is int
                and permissions in {0o600, 0o644}
                and (
                    attachment is None or (isinstance(attachment, str) and re.fullmatch("att-[0-9a-f]{32}", attachment))
                )
            ):
                try:
                    _regular_file.validate_path(path)
                    if value == cls(path, digest, permissions, attachment).to_json() and re.fullmatch(
                        "sha256:[0-9a-f]{64}", digest
                    ):
                        return cls(path, digest, permissions, attachment)
                except ValueError:
                    pass
        raise InvalidRepositoryStateError("Invalid local workspace checkout requirement.")

    def verify_attachment(self, current: str | None, lineage: tuple[str, ...]) -> None:
        if self.attachment_id != current and (
            current is None or self.attachment_id is None or self.attachment_id not in lineage
        ):
            raise InvalidRepositoryStateError("Local checkout observation belongs to an unverified attachment.")

    def matches(self, file: tuple[bytes, int] | None) -> bool:
        return file is not None and file[1] == pygit2.GIT_FILEMODE_BLOB and _regular_file.digest(file[0]) == self.digest


def checkout_transition(
    store: Store, retained: ValidatedRetainedWorkspace, repo: pygit2.Repository
) -> dict[str, object]:
    """Bind a local observation to this sealed execution and its verified output alone."""
    scope = retained.entry_scope
    tip = store.resolve_to_commit(scope.ref)
    if tip is None:
        raise InvalidRepositoryStateError("Missing retained execution history.")
    if read_effect_json(store._repo, tip).get("mg", {}).get("operation", {}).get("phase") != "completed":
        return {}
    runtime = project_pointer_history(store._repo, tip)
    if runtime.kind == "filesystem.seal_snapshot":
        start = runtime.commits[-1]
        if "seal_owner" not in start.metadata:
            return {}
        if len(start.parent_oids) != 1 or (prior := store.resolve_to_commit(start.parent_oids[0])) is None:
            raise InvalidRepositoryStateError("Missing retained execution predecessor.")
        runtime = project_pointer_history(store._repo, prior)
        if runtime.operation_id != start.metadata.get("execution_id"):
            raise InvalidRepositoryStateError("Retained execution predecessor changed.")
    execution = runtime.commits[-1]
    request = execution.metadata.get("seal_request")
    if not isinstance(request, dict) or "checkout" not in request:
        return {}
    requirement = CheckoutRequirement.parse(request["checkout"])
    requirement.verify_attachment(getattr(store, "_attachment_id", None), getattr(store, "_attachment_lineage", ()))
    if (
        request.get("creation") != scope.creation_oid
        or request.get("parent") != retained.loaded.handoff.parent_ref
        or runtime.world_ref != scope.ref
        or runtime.world_id != scope.world_id
        or not requirement.matches(read_substrate_workspace_file(repo, retained.head.head, requirement.path))
    ):
        raise InvalidRepositoryStateError("Local workspace observation disagrees with retained candidate.")
    return {"checkout": requirement.to_json()}


def pending_checkout(
    current: str | None, completed: object, read_world: Callable[[str], WorldCommit] | None
) -> dict[str, object]:
    """Walk only input worlds, excluding sibling, discarded and archived candidates."""
    if read_world is None:
        raise InvalidRepositoryStateError("Missing selected workspace history.")
    pending: dict[str, object] = {}
    while current != completed:
        if current is None:
            raise InvalidRepositoryStateError("Workspace checkpoint is outside selected history.")
        world = read_world(current)
        if "checkout" in world.transition:
            requirement = CheckoutRequirement.parse(world.transition["checkout"])
            pending.setdefault(requirement.path, requirement.to_json())
        current = world.transition.get("input_world")
    return pending
