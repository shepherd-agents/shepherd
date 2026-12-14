"""Neutral low-level multi-ref CAS transaction primitive.

Journal and accelerator owners contribute :class:`RefMove` instances to one
``git update-ref --stdin`` batch. Expected-OID and lock-preparation refusal occur
before ref updates. A later filesystem failure can partially apply the batch and
leave lock files. A nonzero exit is not proof of rollback; callers must reconcile
authority and derived state before retrying or claiming clean refusal.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pygit2

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._publication_ownership import publication_writer_fds

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True)
class RefMove:
    """One ref mutation in a ``git update-ref --stdin`` transaction.

    Exactly three shapes, validated at construction so impossible states cannot be built:

    - **create** — ``new_oid`` set, ``expected_oid`` None (the batch is rejected if the ref exists).
    - **update** — ``new_oid`` set, ``expected_oid`` set (CAS: the ref must currently target ``expected_oid``).
    - **delete** — ``new_oid`` None, ``expected_oid`` set (delete iff the ref still targets ``expected_oid``).
    """

    ref: str
    new_oid: str | None
    expected_oid: str | None

    def __post_init__(self) -> None:
        if not pygit2.reference_is_valid_name(self.ref):
            raise InvalidRepositoryStateError(f"invalid ref name: {self.ref!r}")
        if self.new_oid is None and self.expected_oid is None:
            raise InvalidRepositoryStateError(
                f"RefMove for {self.ref!r} is a no-op: neither new_oid (create/update) nor expected_oid (delete)"
            )

    def command(self) -> str:
        """Render the single ``git update-ref --stdin`` line for this move."""
        if self.new_oid is None:
            return f"delete {self.ref} {self.expected_oid}\n"
        if self.expected_oid is None:
            return f"create {self.ref} {self.new_oid}\n"
        return f"update {self.ref} {self.new_oid} {self.expected_oid}\n"


@dataclass(frozen=True)
class UpdateRefStdinResult:
    """Outcome of a ``git update-ref --stdin`` batch.

    ``ok`` is True iff the whole batch committed. On failure, ``detail`` carries git's
    stderr/stdout so the caller can surface a real error. The caller should classify *retry vs
    surface* by re-checking WHICH ref moved (version-independent), not by parsing ``detail``.
    """

    ok: bool
    detail: str = ""


def run_update_ref_stdin(repo: pygit2.Repository, moves: Sequence[RefMove]) -> UpdateRefStdinResult:
    """Submit one expected-OID-checked ref batch.

    ``ok=True`` reports Git's successful commit. ``ok=False`` includes preparation
    refusal and uncertain late failure, with diagnostic output in ``detail``.
    Late failure can advance some refs; this wrapper promises no rollback.
    Raises :class:`InvalidRepositoryStateError` if Git could not be launched.
    """
    try:
        result = subprocess.run(
            ["git", "update-ref", "--stdin"],
            cwd=repo.path,
            input="".join(move.command() for move in moves),
            pass_fds=publication_writer_fds(),
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError as exc:
        raise InvalidRepositoryStateError(f"failed to run git update-ref --stdin: {exc}") from exc
    if result.returncode == 0:
        return UpdateRefStdinResult(ok=True)
    detail = (result.stderr or result.stdout or "git update-ref --stdin rejected").strip()
    return UpdateRefStdinResult(ok=False, detail=detail)
