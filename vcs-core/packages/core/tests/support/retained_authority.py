"""Shared copy-backend fixtures for retained authority recovery tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from vcs_core import Store, VcsCore, build_builtin_substrate_context
from vcs_core.runtime_substrate import TaskTraceSubstrateDriver
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.testing import permission_plan_digest, retained_output_settlement_ref

_PLAN = {
    "schema": "shepherd.permission-plan.v1",
    "fallback": "enforce",
    "assignments": [
        {
            "monitor": "carrier_check_at_commit",
            "timing": "commit",
            "route": "retained_output_selection",
            "completeness_basis": "real selected tree",
            "tamper_basis": "coordinator settlement",
            "confinement": None,
            "evidence": {
                "effective_match_digest": "original-match",
                "authority_surface_plan_digest": "original-surface",
            },
        }
    ],
}
_OPTIONS = {
    "authority_operation_id": "original_authority",
    "effective_match_digest": "original-match",
    "authority_surface_plan_digest": "original-surface",
    "permission_plan_digest": permission_plan_digest(_PLAN),
    "permission_plan_descriptor": _PLAN,
}
_SETTLEMENT = "original_authority_settlement"


def _open(root: Path) -> VcsCore:
    root.mkdir(parents=True, exist_ok=True)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store, workspace=root, config={"backend": "copy"})
    mg = VcsCore(
        str(root),
        substrates=[MarkerSubstrate(context), FilesystemSubstrate(context), TaskTraceSubstrateDriver()],
        store=store,
    )
    mg.activate()
    return mg


def _writer(root: Path) -> tuple[VcsCore, str]:
    initial = _open(root)
    try:
        initial.exec("filesystem", "write", scope=initial.ground, path="base.txt", content=b"baseline\n")
    finally:
        initial.deactivate(warn_on_open_scopes=False)
    mg = _open(root)
    writer = mg.fork(mg.ground, "writer", hints={"isolated": True})
    mg.exec("filesystem", "write", scope=writer, path="candidate.txt", content=b"selected\n")
    sealed = mg.seal(writer)
    receipt_ref = retained_output_settlement_ref(
        scope_name=sealed.handoff.scope_name,
        scope_instance_id=sealed.handoff.scope_instance_id,
        binding=sealed.handoff.binding,
        candidate_id=sealed.handoff.candidate_id,
    )
    return mg, receipt_ref


def _authority_fields(receipt: Any) -> tuple[str | None, str | None, str | None]:
    return receipt.authority_operation_id, receipt.authority_settlement_operation_id, receipt.authority_outcome
