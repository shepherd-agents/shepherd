"""Operation-journal lifecycle and per-journal validation.

The manager delegates lifecycle operations here. Membership writes use the journal
store's expected-OID primitives under installation publication ownership. Late
multi-ref failures may partially apply; general reconciliation remains with the
prepared-registration publication owner.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._publication_ownership import PublicationOwnership, publication_owned
from vcs_core._world_storage_records import (
    OperationJournalFsckReport,
    _candidate_revision_to_json,
    _candidate_tuple_matches_head,
    _extend_candidate_ref_issues,
    _extend_final_evidence_issues,
    _issue,
    _operation_final_evidence_from_world,
    _optional_payload_str,
    _prepared_operation_from_json,
    _required_payload_str,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from vcs_core._substrate_store import SubstrateStore
    from vcs_core._world_operation_builder import (
        PreparedCandidateTupleRecord,
        PreparedWorldOperation,
    )
    from vcs_core._world_operation_journal import (
        OperationJournalEntry,
        OperationJournalHistory,
        OperationJournalStore,
        OperationJournalSummary,
    )
    from vcs_core._world_publication_plan import PublicationPlan
    from vcs_core._world_storage_records import OperationFinalEvidence
    from vcs_core._world_store import WorldStore
    from vcs_core._world_types import StructuredIssue, SubstrateHead


class OperationJournalController:
    """Owns the operation-journal lifecycle."""

    def __init__(
        self,
        *,
        publication_ownership: PublicationOwnership,
        operation_journal: OperationJournalStore,
        world_store: WorldStore,
        stores: Mapping[str, SubstrateStore],
        validate_prepared_operation_admission: Callable[[PreparedWorldOperation], None],
        validate_publication_plan: Callable[..., None],
    ) -> None:
        self._publication_ownership = publication_ownership
        self._operation_journal = operation_journal
        self._world_store = world_store
        self._stores = stores
        # Injected validators — coordinator-owned admission and publication-home plan
        # validation — passed as callables so the controller holds no manager back-ref.
        self._validate_prepared_operation_admission = validate_prepared_operation_admission
        self._validate_publication_plan = validate_publication_plan

    @publication_owned
    def open_operation_journal(
        self,
        *,
        operation_id: str,
        operation_kind: str,
        target_ref: str,
        input_world_oid: str | None,
        parent_operation_id: str | None = None,
        causal_links: Mapping[str, object] | None = None,
        request_bytes: bytes | None = None,
    ) -> OperationJournalEntry:
        return self._operation_journal.open_operation(
            operation_id=operation_id,
            operation_kind=operation_kind,
            target_ref=target_ref,
            input_world_oid=input_world_oid,
            parent_operation_id=parent_operation_id,
            causal_links=causal_links,
            request_bytes=request_bytes,
        )

    @publication_owned
    def record_operation_prepared(
        self,
        operation_id: str,
        *,
        prepared: PreparedWorldOperation,
    ) -> OperationJournalEntry:
        if prepared.operation_id != operation_id:
            raise InvalidRepositoryStateError("operation journal operation_id disagrees with prepared operation")
        try:
            prepared.require_candidate_tuples()
        except ValueError as exc:
            raise InvalidRepositoryStateError(str(exc)) from exc
        self._validate_prepared_operation_admission(prepared)
        selected = dict(prepared.selected or {})
        candidate_outcomes = tuple(
            outcome.to_json(final_operation_id=operation_id) for outcome in prepared.candidate_outcomes
        )
        prepared_json = prepared.to_json()
        _prepared_operation_from_json(prepared_json)
        return self._operation_journal.append(
            operation_id,
            status="prepared",
            updates={
                "candidate_refs": [_candidate_revision_to_json(candidate) for candidate in prepared.candidate_refs],
                "candidate_outcomes": [dict(outcome) for outcome in candidate_outcomes],
                "selected": selected,
                "prepared_world_operation": prepared_json,
                "prepared_world_operation_digest": prepared.prepared_operation_digest(),
            },
        )

    @publication_owned
    def record_operation_finalized(
        self,
        operation_id: str,
    ) -> OperationJournalEntry:
        prepared = self._prepared_operation_from_journal_tip(operation_id)
        if prepared is None:
            raise InvalidRepositoryStateError("operation finalization requires a prepared operation")
        finalized = prepared.finalize()
        if finalized.operation_id != operation_id:
            raise InvalidRepositoryStateError("operation journal operation_id disagrees with finalized operation")
        return self._operation_journal.append(
            operation_id,
            status="finalized",
            updates={
                "candidate_refs": [_candidate_revision_to_json(candidate) for candidate in finalized.candidate_refs],
                "candidate_commits": list(finalized.operation_final.payload["candidate_commits"]),
                "candidate_outcomes": list(finalized.candidate_outcome_payloads),
                "selected": dict(finalized.selected or {}),
                "snapshot": finalized.snapshot.to_json(),
                "snapshot_digest": finalized.snapshot_digest,
                "transition": dict(finalized.transition),
                "parents": list(finalized.parents),
                "operation_final": finalized.operation_final.payload,
                "operation_final_digest": finalized.operation_final_digest,
            },
        )

    def _prepared_operation_from_journal_tip(self, operation_id: str) -> PreparedWorldOperation | None:
        history = self.read_operation_journal(operation_id)
        prepared_value = history.tip.payload.get("prepared_world_operation")
        if prepared_value is None:
            return None
        if not isinstance(prepared_value, dict):
            raise InvalidRepositoryStateError("operation journal prepared_world_operation must be an object")
        try:
            return _prepared_operation_from_json(prepared_value)
        except (TypeError, ValueError) as exc:
            raise InvalidRepositoryStateError(str(exc)) from exc

    def _prepared_operation_from_any_journal_tip(self, operation_id: str) -> PreparedWorldOperation:
        last_error: Exception | None = None
        for family in ("closed", "open", "archived"):
            try:
                history = self.read_operation_journal(operation_id, family=family)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue
            prepared_value = history.tip.payload.get("prepared_world_operation")
            if not isinstance(prepared_value, dict):
                raise InvalidRepositoryStateError(
                    f"operation journal {operation_id!r} has no prepared_world_operation payload"
                )
            try:
                return _prepared_operation_from_json(prepared_value)
            except (TypeError, ValueError) as exc:
                raise InvalidRepositoryStateError(str(exc)) from exc
        raise InvalidRepositoryStateError(f"operation journal is missing for {operation_id!r}") from last_error

    def _candidate_tuple_for_selected_head(
        self,
        *,
        operation_id: str,
        producer_operation_id: str,
        candidate_id: str,
        head: SubstrateHead,
    ) -> PreparedCandidateTupleRecord:
        prepared = self._prepared_operation_from_any_journal_tip(operation_id)
        matches = tuple(
            candidate_tuple
            for candidate_tuple in prepared.candidate_tuples
            if _candidate_tuple_matches_head(
                candidate_tuple,
                head,
                producer_operation_id=producer_operation_id,
                candidate_id=candidate_id,
            )
        )
        if len(matches) != 1:
            raise InvalidRepositoryStateError(
                "operation "
                f"{operation_id!r} has no unique prepared candidate tuple for "
                f"{head.binding}@{head.store_id}/{head.resource_id}:{head.head}"
            )
        return matches[0]

    @publication_owned
    def record_operation_world_committed(
        self,
        operation_id: str,
        *,
        world_oid: str,
    ) -> OperationJournalEntry:
        evidence = self._operation_final_evidence(operation_id, world_oid)
        return self._operation_journal.append(
            operation_id,
            status="world_committed",
            updates={
                "world_oid": world_oid,
                "operation_final_digest": evidence.operation_final_digest,
                "selected": evidence.selected,
                "candidate_outcomes": list(evidence.candidate_outcomes),
            },
        )

    @publication_owned
    def record_operation_publishing(
        self,
        operation_id: str,
        *,
        world_oid: str,
        publication_plan: PublicationPlan,
    ) -> OperationJournalEntry:
        history = self.read_operation_journal(operation_id)
        tip = history.tip.payload
        self._validate_publication_plan(
            publication_plan,
            expected_world_oid=world_oid,
            expected_authority_ref=_required_payload_str(tip, "operation journal", "target_ref"),
            expected_input_world_oid=_optional_payload_str(tip, "operation journal", "input_world_oid"),
        )
        evidence = self._operation_final_evidence(operation_id, world_oid)
        updates: dict[str, object] = {
            "world_oid": world_oid,
            "operation_final_digest": evidence.operation_final_digest,
            "selected": evidence.selected,
            "candidate_outcomes": list(evidence.candidate_outcomes),
        }
        updates["publication_plan"] = publication_plan.to_json()
        updates["publication_plan_digest"] = publication_plan.digest()
        return self._operation_journal.append(
            operation_id,
            status="publishing",
            updates=updates,
        )

    @publication_owned
    def record_operation_published(
        self,
        operation_id: str,
        *,
        world_oid: str,
    ) -> OperationJournalEntry:
        evidence = self._operation_final_evidence(operation_id, world_oid)
        return self._operation_journal.append(
            operation_id,
            status="published",
            updates={
                "world_oid": world_oid,
                "operation_final_digest": evidence.operation_final_digest,
                "selected": evidence.selected,
                "candidate_outcomes": list(evidence.candidate_outcomes),
            },
        )

    @publication_owned
    def close_operation_journal(
        self,
        operation_id: str,
        *,
        world_oid: str,
    ) -> OperationJournalEntry:
        evidence = self._operation_final_evidence(operation_id, world_oid)
        return self._operation_journal.close(
            operation_id,
            updates={
                "selected": evidence.selected,
                "candidate_outcomes": list(evidence.candidate_outcomes),
                "world_oid": world_oid,
                "operation_final_digest": evidence.operation_final_digest,
            },
        )

    @publication_owned
    def fail_operation_journal(self, operation_id: str, *, error: str) -> OperationJournalEntry:
        return self._operation_journal.append(operation_id, status="failed", updates={"error": error})

    @publication_owned
    def archive_operation_journal(self, operation_id: str, *, error: str | None = None) -> OperationJournalEntry:
        updates = {} if error is None else {"error": error}
        return self._operation_journal.archive(operation_id, updates=updates)

    @publication_owned
    def cleanup_stale_terminal_operation_open_ref(self, operation_id: str, *, terminal_family: str) -> bool:
        """Remove a terminal journal's stale open ref with an expected-OID check."""
        return self._operation_journal.cleanup_stale_open_ref(operation_id, terminal_family=terminal_family)

    def read_operation_journal(
        self, operation_id: str, *, family: str = "open", tip_oid: str | None = None
    ) -> OperationJournalHistory:
        return self._operation_journal.read(operation_id, family=family, tip_oid=tip_oid)

    def list_operation_journals(self, *, family: str | None = None) -> tuple[OperationJournalSummary, ...]:
        return self._operation_journal.list(family=family)

    def fsck_operation_journal(self, operation_id: str, *, family: str = "open") -> OperationJournalFsckReport:
        issues: list[StructuredIssue] = []
        try:
            history = self.read_operation_journal(operation_id, family=family)
        except (InvalidRepositoryStateError, KeyError, TypeError, ValueError) as exc:
            return OperationJournalFsckReport(
                operation_id=operation_id,
                issue_details=(
                    _issue(
                        "journal_read_failed",
                        str(exc),
                        operation_id=operation_id,
                        recovery_hint="Inspect or archive the operation journal before retrying.",
                    ),
                ),
            )
        tip = history.tip.payload
        _extend_candidate_ref_issues(issues, tip.get("candidate_refs", []), stores=self._stores)
        world_oid = tip.get("world_oid")
        if isinstance(world_oid, str):
            try:
                world = self._world_store.read_world_commit(world_oid)
            except (InvalidRepositoryStateError, KeyError, TypeError, ValueError) as exc:
                issues.append(_issue("journal_world_invalid", str(exc), operation_id=operation_id, world_oid=world_oid))
            else:
                _extend_final_evidence_issues(issues, tip, world, operation_id=operation_id)
        return OperationJournalFsckReport(operation_id=operation_id, issue_details=tuple(issues))

    def _operation_final_evidence(self, operation_id: str, world_oid: str) -> OperationFinalEvidence:
        world = self._world_store.read_world_commit(world_oid)
        evidence = _operation_final_evidence_from_world(world)
        if evidence.operation_id != operation_id:
            raise InvalidRepositoryStateError("operation journal operation_id disagrees with world operation-final")
        return evidence
