"""Drain substrate cleanup under exclusive ownership, retaining only failed work."""

from __future__ import annotations

from builtins import BaseExceptionGroup
from typing import TYPE_CHECKING, Any, cast

from vcs_core._lock import release_session_lock

if TYPE_CHECKING:
    from vcs_core.vcscore import VcsCore


def drain(owner: VcsCore) -> None:
    """Finish each substrate once and keep the session until every owner succeeds."""
    remaining = owner._pending_deactivation
    if remaining is None:
        owner._patch_manager.uninstall_all()
        remaining = list(reversed(owner._lifecycle_substrates))
    failures: list[BaseException] = []
    retry: list[object] = []
    for substrate in remaining:
        try:
            cast("Any", substrate).deactivate()
        except BaseException as exc:  # noqa: BLE001 - drain all and propagate below
            exc.add_note(f"Retry deactivate() for {type(substrate).__name__} on this same host.")
            failures.append(exc)
            retry.append(substrate)
    owner._pending_deactivation = retry
    owner._ground = None
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise BaseExceptionGroup("Substrate cleanup failed. Retry deactivate() on this host.", failures)
    with owner._patch_manager.guard():
        release_session_lock(owner._repo_path, owner._session_id)
    owner._pending_deactivation = None
