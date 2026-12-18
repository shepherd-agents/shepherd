"""Thin public run wrapper for the first workspace-control facade."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from shepherd_runtime.identities import RunRef

from shepherd_dialect.workspace_control.errors import WorkspaceControlError
from shepherd_dialect.workspace_control.identities import RunRefInput, coerce_exact_run_ref

if TYPE_CHECKING:
    from vcs_core.types import RetainedOutputSelectionResult, RetainedOutputSettlementResult

    from shepherd_dialect.trace import RunTrace
    from shepherd_dialect.workspace_control.authority_read_model import RunAuthority
    from shepherd_dialect.workspace_control.changesets import Changeset
    from shepherd_dialect.workspace_control.run_outputs import RunOutput
    from shepherd_dialect.workspace_control.schemas import RunRecord
    from shepherd_dialect.workspace_control.workspace import ShepherdWorkspace


def exact_run(workspace: ShepherdWorkspace, key: RunRefInput) -> WorkspaceRun:
    """Resolve through the keyed ledger only, with no prefix search or execution."""
    workspace._live_session("open a recorded run")
    run_id = coerce_exact_run_ref(key)
    record = workspace.runs.show(RunRef(id=run_id))
    if record is None:
        raise KeyError(run_id)
    if record.run_ref != run_id:
        raise WorkspaceControlError(f"run record disagrees with exact key {run_id!r}")
    return WorkspaceRun(workspace, record)


@dataclass(frozen=True, eq=False)
class WorkspaceRun:
    """An exact recorded attempt and its live workspace output.

    After ``run.select()`` the original attempt still has
    ``run.status == "retained"`` and the live decision has
    ``run.output_state == "selected"``. File reads always use this run's
    snapshot, even if the selected workspace has since advanced.
    """

    _workspace: ShepherdWorkspace = field(repr=False, compare=False)
    record: RunRecord

    @property
    def run_ref(self) -> str:
        return self.record.run_ref

    @property
    def ref(self) -> RunRef:
        """Return this run's typed public identity value."""
        return RunRef(id=self.record.run_ref)

    @property
    def status(self) -> str:
        return self.record.status

    @property
    def outputs(self) -> dict[str, RunOutput]:
        """Return current output wrappers keyed by output name."""
        results: dict[str, RunOutput] = {}
        for output in self._owned_outputs():
            if output.output_name in results:
                raise WorkspaceControlError(f"run {self.run_ref!r} has multiple outputs named {output.output_name!r}")
            results[output.output_name] = output
        return results

    def _owned_outputs(self) -> tuple[RunOutput, ...]:
        outputs = self._workspace.runs.outputs(run_ref=self.ref)
        for output in outputs:
            if output.owner.kind != "run" or output.owner.run_id != self.run_ref:
                raise WorkspaceControlError(f"run {self.run_ref!r} does not own output {output.output_id!r}")
        return outputs

    def _whole_output(self) -> RunOutput:
        """Require one fresh, unfiltered workspace result before a direct operation."""
        outputs = self._owned_outputs()
        if not outputs:
            raise WorkspaceControlError(f"run {self.run_ref!r} ({self.status}) has no published workspace output")
        if len(outputs) != 1:
            raise WorkspaceControlError(f"run {self.run_ref!r} has multiple outputs, use the explicit output API")
        output = outputs[0]
        if output.output_name != "workspace" or output.binding != "workspace":
            raise WorkspaceControlError(f"run {self.run_ref!r} requires a whole workspace output")
        if output.descriptor.materialization_kind != "tree" or output.state == "invalid":
            raise WorkspaceControlError(f"run {self.run_ref!r} has no valid retained workspace tree")
        return output

    @property
    def output_state(self) -> str:
        """Return current custody even when the recorded attempt predates settlement."""
        return self._whole_output().state

    @property
    def changed_paths(self) -> tuple[str, ...]:
        """Return the delta against this attempt's original input."""
        return self._whole_output().changed_paths

    def read_text(self, path: str) -> str:
        """Read UTF-8 from the retained candidate, including unchanged files."""
        file = self._whole_output().read_file(path)
        if file is None:
            raise FileNotFoundError(f"file {path!r} absent from run {self.run_ref!r}")
        return file[0].decode("utf-8")

    def read_json(self, path: str) -> object:
        """Parse JSON from the same retained view as read_text."""
        return json.loads(self.read_text(path))

    def trace(self) -> RunTrace | None:
        """Resolve the exact recorded trace, independent of output custody."""
        from shepherd_dialect.trace import RunTrace

        trace = self._workspace.runs.trace(self.ref)
        if trace is not None and not isinstance(trace, RunTrace):
            raise WorkspaceControlError(f"run {self.run_ref!r} has an invalid trace")
        return trace

    def select(self) -> RetainedOutputSelectionResult:
        """Select the complete result if its input is still selected."""
        return self._whole_output().select()

    def apply(self) -> RetainedOutputSettlementResult:
        """Combine this result with path-disjoint changes to its parent."""
        return self._whole_output().apply()

    def release(self) -> RetainedOutputSettlementResult:
        """Consume the decision without changing the selection."""
        return self._whole_output().release()

    def discard(self) -> RetainedOutputSettlementResult:
        """Record a discard of the complete result."""
        return self._whole_output().discard()

    def output(self, name: str = "workspace") -> RunOutput:
        """Return one current output wrapper by output name."""
        try:
            return self.outputs[name]
        except KeyError as exc:
            raise WorkspaceControlError(f"run {self.run_ref!r} has no output named {name!r}") from exc

    def changeset(self, name: str = "workspace") -> Changeset:
        """Return the read-only changeset view for one run output, or one bound sub-root.

        ``name`` is an output name (``"workspace"``, the whole delta) or — for a Lane C
        multi-binding run — a bound binding name, which returns the whole-delta changeset narrowed
        to that binding's root prefix (a free prefix-filter VIEW; custody is unchanged). An unknown
        name fails closed.
        """
        if name == "workspace":
            return self._whole_output().changeset()
        per_binding = self._per_binding_roots()
        if name in per_binding:
            return self._whole_output().changeset().narrowed_to_binding(name=name, root=per_binding[name])
        return self.output(name).changeset()

    def _per_binding_roots(self) -> dict[str, str]:
        """Return the run's recorded ``binding name -> workspace-relative sub-root`` map (Lane C)."""
        from collections.abc import Mapping

        context = self.record.authority_context
        per_binding = None if context is None else context.per_binding_authority
        if not isinstance(per_binding, Mapping):
            return {}
        roots: dict[str, str] = {}
        for name, entry in per_binding.items():
            if isinstance(entry, Mapping) and isinstance(entry.get("root"), str):
                roots[str(name)] = str(entry["root"])
        return roots

    def authority(self) -> RunAuthority:
        """Return the validated persisted authority view for this run."""
        from shepherd_dialect.workspace_control.authority_read_model import run_authority_from_record

        return run_authority_from_record(self.record)

    def refresh(self) -> WorkspaceRun:
        """Re-read the run record through the owning workspace."""
        record = self._workspace.runs.show(self.ref)
        if record is None:
            raise WorkspaceControlError(f"run {self.run_ref!r} is no longer visible")
        return WorkspaceRun(self._workspace, record)

    def to_json(self) -> dict[str, object]:
        """Return a compact JSON-shaped projection."""
        return {
            "run_ref": self.run_ref,
            "status": self.status,
            "record": self.record.to_json(),
            "outputs": {name: output.to_json() for name, output in self.outputs.items()},
        }
