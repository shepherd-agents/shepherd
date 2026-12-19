"""Read-only projection of the original file owner's verified restart evidence."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pygit2

from vcs_core._pygit2_helpers import require_commit
from vcs_core._workspace_external import ExternalWorkspace, git_visibility
from vcs_core._workspace_materialization import classify_physical
from vcs_core.git_store import causal_interval
from vcs_core.types import CheckoutPath, MaterializationPhase, MaterializationPlan

if TYPE_CHECKING:
    from pathlib import Path

    from vcs_core._materialization_run import MaterializationRun
    from vcs_core._physical_files import ExactPhysicalState
    from vcs_core._workspace_materialization import FrozenWorkspaceInput

_VERIFY = "Run `vcs-core recover-materialization --mode verify` to finish verification and cleanup."
_REPAIR = "Run `vcs-core recover-materialization --mode repair` to finish only the outstanding writes."
_PRESERVE = "Preserve the checkout and original recovery evidence. Inspect the reported conflict before proceeding."


def unverified_plan(run: MaterializationRun | None, reason: str, *, unused: bool = False) -> MaterializationPlan:
    """Insufficient proof never becomes an empty successful preview."""
    return MaterializationPlan(
        phases=[],
        commits_ahead=0,
        recovery={
            "run_id": run.run_id if run else None,
            "phase": run.phase.value if run else None,
            "verdict": "satisfied" if unused else "unknown",
            "checkpoint_published": False if unused else None,
            "scalar_published": False if unused else None,
            "diagnostic": reason,
            "next_action": _VERIFY if unused else _PRESERVE,
        },
    )


def _interval_size(frozen: FrozenWorkspaceInput) -> int:
    def endpoint(key: str) -> pygit2.Commit:
        oid = pygit2.Oid(hex=str(frozen.descriptor[key]))
        return require_commit(frozen.repo, oid, context="original materialization cursor")

    return len(causal_interval(frozen.repo, endpoint("scalar_baseline_oid"), endpoint("scalar_target_oid")))


def interrupted_plan(
    run: MaterializationRun,
    frozen: FrozenWorkspaceInput,
    workspace: Path,
    *,
    published: bool,
    scalar: bool,
    admission_issue: str | None,
) -> MaterializationPlan:
    """Only classify protected original inputs. A later selection cannot retarget this run."""
    observed: dict[str, ExactPhysicalState] = {}
    issues: dict[str, str] = {}
    states = classify_physical(workspace, frozen, observed=observed, issues=issues, published=published)
    target = frozen.target_modes()
    staging = frozen.staging()

    def action(path: str) -> str:
        if published:
            return "completed"
        if states[path] in {"blocked", "unknown"}:
            return states[path]
        if states[path] == "target":
            attempt = staging.read(path)
            if (
                attempt
                and attempt.phase in {"ready", "complete"}
                and (attempt.staging is not None or (path not in target and attempt.previous is not None))
            ):
                return "completed"
            return "matching"
        if path not in target:
            return "delete"
        return "create" if observed[path].kind == "absent" else "replace"

    changes = frozen.changes()
    checkout = tuple(CheckoutPath(item.path, item.status, action(item.path)) for item in changes)
    warnings = list(dict.fromkeys(([admission_issue] if admission_issue else []) + list(issues.values())))
    if published and scalar:
        verdict, remedy = "satisfied", _VERIFY
        detail = "Both completion records are verified. Only cleanup remains. Later checkout edits will be preserved."
    elif "unknown" in states.values():
        verdict, remedy = "unknown", _PRESERVE
        detail = "A prior effect is uncertain. No further write is authorized."
    elif warnings:
        verdict, remedy = "blocked", _PRESERVE
        detail = "The original run is blocked. No further write is authorized."
    elif any(item.action in {"replace", "create", "delete"} for item in checkout):
        verdict, remedy = "outstanding", _REPAIR
        detail = "The original run has verified outstanding file writes."
    else:
        verdict, remedy = "satisfied", _VERIFY
        detail = "Files match the original target. Completion is still pending."
    if warnings:
        detail += " " + " ".join(warnings[:5])
        if len(warnings) > 5:
            detail += f" Plus {len(warnings) - 5} more issues."
    visibility = git_visibility(workspace, target) if ExternalWorkspace(workspace).git_workspace else {}
    return MaterializationPlan(
        phases=[MaterializationPhase("auto", list(changes), [])],
        commits_ahead=0 if scalar else _interval_size(frozen),
        checkout=checkout,
        git=visibility,
        recovery={
            "run_id": run.run_id,
            "phase": run.phase.value,
            "verdict": verdict,
            "checkpoint_published": published,
            "scalar_published": scalar,
            "next_action": remedy,
            "diagnostic": detail,
        },
    )
