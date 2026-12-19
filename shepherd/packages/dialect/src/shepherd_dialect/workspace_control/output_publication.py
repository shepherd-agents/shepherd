"""Private publication helpers for trace-owned run outputs."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from shepherd2 import TRUSTED_APPEND_CONTEXT, AppendBatch, AppendGroup, OwnerCutoffSpec
from shepherd2.kernel.facts import TRUSTED_READ_CONTEXT
from shepherd2.schemas.run_outputs import project_run_output_descriptors
from shepherd2.trace_store import SQLiteTraceStore

if TYPE_CHECKING:
    from vcs_core.runtime_api import VcsCore

    from shepherd_dialect.workspace_control.outputs import RunOutputPublicationDraft
    from shepherd_dialect.workspace_control.schemas import RunOutputCitationRef


def publish_run_output_descriptor(
    trace_store_path: str | Path,
    draft: RunOutputPublicationDraft,
    *,
    verify_custody: VcsCore | None = None,
) -> RunOutputCitationRef:
    """Publish or reuse one trace-owned RunOutput descriptor and return its run citation."""
    path = Path(trace_store_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    owner = draft.trace_ref.execution_id
    batch = AppendBatch(
        append_intent_id=f"intent:run-output-descriptor:{draft.trace_ref.run_id}:{draft.output_name}",
        groups=(AppendGroup(trace_owner_id=owner, fact_drafts=(draft.descriptor_fact(),)),),
    )
    with SQLiteTraceStore(path) as store:
        # The descriptor may have committed before its frontier. A different
        # append intent on this owner must never turn into a duplicate output.
        history = store.read_owner_prefix(TRUSTED_READ_CONTEXT, owner, through=sys.maxsize)
        existing = project_run_output_descriptors(history, owner).get(draft.output_name)
        if existing is not None:
            (expected,) = store.preview_record_ids(TRUSTED_APPEND_CONTEXT, batch)
            if existing.locator.descriptor_fact_id != expected:
                raise ValueError("conflicting output descriptor for this execution")
            descriptor_id = expected
        else:
            (descriptor_id,) = store.append(TRUSTED_APPEND_CONTEXT, batch).fact_ids
        store.publish_frontier(
            TRUSTED_APPEND_CONTEXT,
            OwnerCutoffSpec(
                frontier_id=draft.trace_ref.frontier_id,
                target_trace_owner_id=draft.trace_ref.execution_id,
                through_fact_id=descriptor_id,
            ),
        )
        citation = draft.citation_ref(descriptor_fact_id=descriptor_id)
        if verify_custody is not None:
            from shepherd_dialect.workspace_control.outputs import RunOutputResolver

            # Read through the same frontier and custody checks used by consumers
            # before terminal publication can remove the only staged input.
            RunOutputResolver(verify_custody, trace_store=store).resolve((citation,))
        return citation
