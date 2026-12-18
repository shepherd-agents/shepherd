"""Durable materialization run ledger for crash recovery."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Final

from vcs_core._posix_primitives import publish_bytes, sync_directory


class MaterializationRunPhase(str, Enum):
    INTENT_RECORDED = "intent_recorded"
    INPUTS_PROTECTED = "inputs_protected"
    EFFECTS_ATTEMPTED = "effects_attempted"
    COMPLETION_PUBLISHED = "completion_published"
    CLEANUP_COMPLETED = "cleanup_completed"


_RUN_LEDGER_NAME = "materialization-run.json"
_RUN_ARTIFACTS_DIR = "materialization-runs"
_INVALID_RUN_IDS: Final = frozenset({"", ".", ".."})


@dataclass(frozen=True)
class MaterializationRun:
    """Durable push-run ledger used by verify-oriented recovery."""

    session_id: str
    run_id: str
    timestamp: float
    planned_unit_ids: tuple[str, ...]
    completed_unit_ids: tuple[str, ...] = ()
    unit_state: dict[str, dict[str, object]] = field(default_factory=dict)
    scalar_baseline_oid: str | None = None
    scalar_target_oid: str | None = None
    phase: MaterializationRunPhase = MaterializationRunPhase.INTENT_RECORDED

    def with_completed(self, unit_ids: tuple[str, ...]) -> MaterializationRun:
        completed = list(self.completed_unit_ids)
        for unit_id in unit_ids:
            if unit_id not in completed:
                completed.append(unit_id)
        return replace(self, completed_unit_ids=tuple(completed))


def _ledger_path(repo_path: str) -> Path:
    return Path(repo_path) / _RUN_LEDGER_NAME


def _artifacts_root(repo_path: str) -> Path:
    return Path(repo_path) / _RUN_ARTIFACTS_DIR


def _validate_run_id(run_id: str) -> str:
    if run_id in _INVALID_RUN_IDS or "/" in run_id or "\\" in run_id:
        msg = f"invalid materialization run id: {run_id!r}"
        raise ValueError(msg)
    return run_id


def materialization_run_directory(repo_path: str, run_id: str) -> Path:
    return _artifacts_root(repo_path) / _validate_run_id(run_id)


def write_materialization_run(repo_path: str, run: MaterializationRun) -> None:
    path = _ledger_path(repo_path)
    publish_bytes(
        path,
        json.dumps(
            {
                "schema_version": 3,
                "phase": run.phase.value,
                "session_id": run.session_id,
                "run_id": run.run_id,
                "timestamp": run.timestamp,
                "planned_unit_ids": list(run.planned_unit_ids),
                "completed_unit_ids": list(run.completed_unit_ids),
                "unit_state": run.unit_state,
                "scalar_baseline_oid": run.scalar_baseline_oid,
                "scalar_target_oid": run.scalar_target_oid,
            }
        ).encode("utf-8"),
    )


def read_materialization_run(repo_path: str) -> MaterializationRun | None:
    path = _ledger_path(repo_path)
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.get("schema_version") != 3:
        raise ValueError("Unsupported materialization run format; preserve and inspect old pre-1.0 recovery artifacts.")
    for key in ("session_id", "run_id"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"Invalid materialization run field: {key}")
    _validate_run_id(data["run_id"])
    planned = data.get("planned_unit_ids")
    completed = data.get("completed_unit_ids")
    if (
        not isinstance(planned, list)
        or not isinstance(completed, list)
        or not all(isinstance(value, str) and value for value in (*planned, *completed))
        or len(set(planned)) != len(planned)
        or not set(completed) <= set(planned)
    ):
        raise ValueError("Invalid materialization run unit identities.")
    for key in ("scalar_baseline_oid", "scalar_target_oid"):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise ValueError(f"Invalid materialization run field: {key}")
    if not isinstance(data.get("timestamp"), (int, float)):
        raise TypeError("Invalid materialization run timestamp.")
    states = data.get("unit_state")
    if (
        not isinstance(states, dict)
        or not set(states) <= set(planned)
        or not all(isinstance(state, dict) for state in states.values())
    ):
        raise TypeError("Invalid materialization run unit state.")
    return MaterializationRun(
        phase=MaterializationRunPhase(data.get("phase")),
        session_id=str(data["session_id"]),
        run_id=str(data["run_id"]),
        timestamp=float(data["timestamp"]),
        planned_unit_ids=tuple(planned),
        completed_unit_ids=tuple(completed),
        unit_state={str(unit_id): dict(state) for unit_id, state in dict(data["unit_state"]).items()},
        scalar_baseline_oid=data["scalar_baseline_oid"],
        scalar_target_oid=data["scalar_target_oid"],
    )


def mark_materialization_units_completed(repo_path: str, unit_ids: tuple[str, ...]) -> MaterializationRun | None:
    run = read_materialization_run(repo_path)
    if run is None:
        return None
    updated = run.with_completed(unit_ids)
    write_materialization_run(repo_path, updated)
    return updated


def clear_materialization_run(repo_path: str) -> None:
    run: MaterializationRun | None = None
    corrupt_ledger = False
    try:
        run = read_materialization_run(repo_path)
    except (OSError, TypeError, ValueError, KeyError):
        corrupt_ledger = True
    if run is None:
        if corrupt_ledger:
            _clear_materialization_artifacts(repo_path)
        _ledger_path(repo_path).unlink(missing_ok=True)
        return
    _clear_materialization_run_artifacts(repo_path, run.run_id)
    _ledger_path(repo_path).unlink(missing_ok=True)
    sync_directory(Path(repo_path))


def _clear_materialization_run_artifacts(repo_path: str, run_id: str) -> None:
    try:
        run_dir = materialization_run_directory(repo_path, run_id)
    except ValueError:
        return
    root = _artifacts_root(repo_path).resolve(strict=False)
    resolved = run_dir.resolve(strict=False)
    if root not in (resolved, *resolved.parents):
        return
    if run_dir.is_symlink() or run_dir.is_file():
        run_dir.unlink(missing_ok=True)
    elif run_dir.exists():
        shutil.rmtree(run_dir)


def _clear_materialization_artifacts(repo_path: str) -> None:
    root = _artifacts_root(repo_path)
    if not root.exists():
        return
    if root.is_symlink() or root.is_file():
        root.unlink(missing_ok=True)
        return
    for child in root.iterdir():
        if child.is_symlink() or child.is_file():
            child.unlink(missing_ok=True)
        elif child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
