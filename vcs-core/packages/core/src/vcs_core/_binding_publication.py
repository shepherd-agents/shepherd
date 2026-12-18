"""Owner-admitted evidence staging and one recoverable world publication."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vcs_core._operation_journal_inventory import admission_operation_journal_items
from vcs_core._preparation_bootstrap import configured_bootstrap, validate_bootstrap_record
from vcs_core._preparation_io import context_identity, existing_context_identity
from vcs_core._query_readiness import RuntimeAdmissionContext
from vcs_core._substrate_driver import CommandRequest, DriverContext
from vcs_core._world_operation_builder import (
    CandidateSelection,
    OperationFinalBuilder,
    PreparedCandidateTupleRecord,
    PreparedWorldOperation,
)
from vcs_core._world_recovery import (
    _authority_ref_protects_world,
    _terminal_history,
    archive_failed_operation,
    complete_committed_operation,
)
from vcs_core._world_refs import candidate_ref, operation_journal_ref
from vcs_core._world_storage_records import DEFAULT_GROUND_REF
from vcs_core._world_transition_coordinator import dispatch_driver
from vcs_core._world_types import WORLD_TRANSITION_SCHEMA, CandidateRevision, WorldSnapshot

if TYPE_CHECKING:
    from vcs_core._binding_contracts import ResolvedDriverBinding
    from vcs_core._binding_snapshot import BindingSnapshot
    from vcs_core._file_image import FileImageManifest, FileImageRef
    from vcs_core._image_request import StoredFileImage
    from vcs_core._world_operation_journal import OperationJournalHistory
    from vcs_core.vcscore import VcsCore

_ISSUER = object()
_KIND = "vcs_core.prepared_bindings.v2"


@dataclass(frozen=True)
class BindingPublicationPolicy:
    """Host configuration for a bounded set of evidence-binding commands on ground."""

    control_root: Path
    commands: tuple[tuple[str, str], ...]
    # A second exact profile is host policy. When configured, the primary
    # profile requires independent bootstrap authority and the alternate
    # never carries it, even after lazy provisioning.
    without_preparation: tuple[tuple[str, str], ...] | None = None

    def __post_init__(self) -> None:
        if type(self.commands) is not tuple or not 1 <= len(self.commands) <= 8:
            raise ValueError("publication requires one to eight configured binding commands")
        for pair in self.commands:
            if (
                type(pair) is not tuple
                or len(pair) != 2
                or any(type(value) is not str or not 1 <= len(value.encode()) <= 512 for value in pair)
            ):
                raise ValueError("invalid publication binding command")
        if len({pair[0] for pair in self.commands}) != len(self.commands):
            raise ValueError("publication bindings must be distinct")
        if self.without_preparation is not None:
            BindingPublicationPolicy(self.control_root, self.without_preparation)
            if self.commands == self.without_preparation or not set(self.without_preparation) < set(self.commands):
                raise ValueError("alternate commands require a distinct, exact host-selected subset")
        object.__setattr__(self, "control_root", Path(self.control_root).absolute())


@dataclass(frozen=True)
class BindingPublicationReceipt:
    """Observed mechanism state; publication outcome is separate from bookkeeping."""

    operation_ref: str
    request_digest: str
    journal_oid: str
    state: str
    outcome: str
    world_oid: str | None
    selected_heads: tuple[tuple[str, str], ...]
    cleanup_pending: bool


@dataclass(frozen=True)
class StagedBindingRevision:
    """An operation's retained candidate coordinates; this value does not imply selection."""

    operation_ref: str
    binding: str
    store_id: str
    resource_id: str
    head: str
    payload: dict[str, Any]


def _publication_refs(owner: VcsCore) -> set[str]:
    from vcs_core._world_operation_journal import OperationJournalStore
    from vcs_core._world_refs import operation_journal_family_prefix

    repo = owner._world_storage().world_store.repo
    journals = OperationJournalStore(repo)
    references: set[str] = set()
    # Scan open first, then retained terminals, preserving partially moved obligations.
    for family in ("open", "closed", "archived"):
        for ref in tuple(repo.references):
            if not ref.startswith(operation_journal_family_prefix(family)):
                continue
            try:
                oid = str(repo.references[ref].target)
            except KeyError:
                continue
            operation = journals._read_entry(oid).payload["operation_id"]
            if operation.startswith("publication:v1:"):
                references.add(operation)
    return references


def read_binding_publications(
    owner: VcsCore, policy: BindingPublicationPolicy
) -> tuple[tuple[BindingPublicationReceipt, bytes, tuple[str, ...]], ...]:
    """Read original operations including cleanup obligations, without issuing a writer to the caller."""
    references = _publication_refs(owner)
    if not references:
        return ()
    reader = PreparedBindingsCapability(owner, policy, issuer=_ISSUER, existing_only=True)
    manager = owner._world_storage()
    observed = []
    for ref in sorted(references):
        journal = reader._history(ref)
        recorded = journal.tip.payload["causal_links"]["publication"]["commands"]
        if tuple((row[0], row[1]) for row in recorded) not in (policy.commands, policy.without_preparation):
            raise ValueError("unexpected registration publication commands")
        staged = tuple(
            row[0] for row in recorded if candidate_ref(ref, row[0], "primary") in manager.store(row[4]).repo.references
        )
        assert journal.tip.request_bytes is not None
        observed.append((reader.inspect(ref), journal.tip.request_bytes, staged))
    return tuple(observed)


class PreparedBindingsCapability:
    """One active owner's scoped publication authority; no task or worker authority.

    Candidate refs and their existing typed sidecars retain staging progress.
    The journal owns immutable input before the first candidate. No second
    staging database or partial selected world is needed.
    """

    def __init__(
        self, owner: VcsCore, policy: BindingPublicationPolicy, *, issuer: object, existing_only: bool = False
    ) -> None:
        if issuer is not _ISSUER:
            raise PermissionError("publication capability requires host configuration")
        self._owner, self._policy = owner, policy
        self._context = (existing_context_identity if existing_only else context_identity)(policy.control_root)
        self._live: set[str] = set()

    @property
    def context_id(self) -> str:
        """Administrative context identity; possession grants no mutation rights."""
        self._check_context()
        return self._context

    def _check_context(self) -> None:
        if existing_context_identity(self._policy.control_root) != self._context:
            raise ValueError("publication context changed after issuance")

    def _ref(self, operation_id: str) -> str:
        if type(operation_id) is not str or not 1 <= len(operation_id.encode()) <= 128:
            raise ValueError("invalid publication operation ID")
        return f"publication:v1:{self._context}:{hashlib.sha256(operation_id.encode()).hexdigest()}"

    def _check_ref(self, reference: str) -> None:
        self._check_context()
        if (
            type(reference) is not str
            or re.fullmatch(rf"publication:v1:{self._context}:[0-9a-f]{{64}}", reference) is None
        ):
            raise ValueError("publication reference belongs to another context")

    def _history(self, reference: str) -> OperationJournalHistory:
        self._check_ref(reference)
        manager = self._owner._world_storage()
        # Terminal refs are retained. Recheck them after open so a concurrent
        # open -> terminal move cannot make an existing operation vanish.
        # Capture one immutable commit; never resolve its mutable ref again.
        for family in ("closed", "archived", "open", "closed", "archived"):
            try:
                tip_oid = str(manager.world_store.repo.references[operation_journal_ref(family, reference)].target)
            except KeyError:
                continue
            history = manager.read_operation_journal(reference, family=family, tip_oid=tip_oid)
            payload = history.tip.payload
            if payload["operation_kind"] != _KIND or history.tip.request_bytes is None:
                raise ValueError("journal is not an admitted binding publication")
            recorded = payload.get("causal_links", {}).get("publication")
            if type(recorded) is not dict or set(recorded) != {"context_id", "workspace", "commands", "preparation"}:
                raise ValueError("publication ownership record is malformed")
            if recorded["context_id"] != self._context or recorded["workspace"] != str(
                Path(self._owner._repo_path).resolve()
            ):
                raise ValueError("publication belongs to another workspace/context")
            if payload["target_ref"] != DEFAULT_GROUND_REF:
                raise ValueError("publication target is outside ground authority")
            validate_bootstrap_record(recorded["preparation"], self._policy.control_root)
            self._validate_recorded_selection(payload, recorded["commands"])
            return history
        raise ValueError("unknown publication operation")

    def _validate_recorded_selection(self, payload: dict[str, Any], commands: Any) -> None:
        if (
            type(commands) is not list
            or not 1 <= len(commands) <= 8
            or any(type(row) is not list or len(row) != 7 or any(type(v) is not str for v in row) for row in commands)
            or len({row[0] for row in commands}) != len(commands)
        ):
            raise ValueError("invalid recorded publication commands")
        if "prepared_world_operation" not in payload:
            return
        prepared = PreparedWorldOperation.from_json(payload["prepared_world_operation"])
        permitted = {row[0]: row for row in commands}
        if {item.candidate.binding for item in prepared.candidate_tuples} != set(permitted):
            raise ValueError("prepared binding set disagrees with admitted authority")
        base = prepared.input_world_oid
        expected = {} if base is None else self._owner._world_storage().read_world(base).snapshot.by_binding()
        actual = prepared.snapshot.by_binding()
        for item in prepared.candidate_tuples:
            c = item.candidate
            _binding, _command, driver, version, store, resource, role = permitted[c.binding]
            previous = expected.get(c.binding)
            parents = () if previous is None else (previous.head,)
            head = actual[c.binding]
            if (
                (c.store_id, c.resource_id, item.transition.driver, item.transition.driver_version)
                != (store, resource, driver, version)
                or item.plan.base_heads != parents
                or item.plan.expected_parent_heads != parents
                or (head.store_id, head.resource_id, head.role, head.head) != (store, resource, role, c.head)
            ):
                raise ValueError("prepared candidate disagrees with admitted driver/base")
            expected[c.binding] = head
        if actual != expected:
            raise ValueError("publication changes an unconfigured binding")

    def _commands_for(self, history: OperationJournalHistory) -> tuple[tuple[str, str], ...]:
        """Resolve the exact immutable command set captured at admission."""
        publication = history.tip.payload["causal_links"]["publication"]
        commands = self._policy.commands
        alternate = self._policy.without_preparation
        if alternate is not None and publication["preparation"] is None:
            commands = alternate
        if publication["commands"] != self._command_identity(commands):
            raise PermissionError("publication binding configuration changed")
        return commands

    def admitted_preparation(self, reference: str) -> dict[str, Any] | None:
        """Read the exact recorded profile without issuing bootstrap authority."""
        history = self._history(reference)
        self._commands_for(history)
        value = history.tip.payload["causal_links"]["publication"]["preparation"]
        return None if value is None else dict(value)

    def _require_preparation(self, reference: str) -> None:
        if self._policy.without_preparation is not None:
            recorded = self.admitted_preparation(reference)
            if recorded is not None and configured_bootstrap(self._owner) != recorded:
                raise PermissionError("recorded bootstrap configuration changed or is unavailable")

    def _admit(self, reference: str | None = None) -> tuple[str, ...]:
        owner = self._owner
        self._check_context()
        if reference is not None:
            self._check_ref(reference)
        scope = owner._live_scope(owner.ground)
        if owner._active_surface() is not None:
            raise PermissionError("publication requires host control outside an execution surface")
        allowed = set(self._live)
        manager = owner._world_storage()
        prefix = f"publication:v1:{self._context}:"
        for item in admission_operation_journal_items(manager):
            operation = item.fields.get("operation_id")
            if not item.issues and isinstance(operation, str) and operation.startswith(prefix):
                allowed.add(operation)
        if reference is not None:
            self._history(reference)
            allowed.add(reference)
        # Validate every exact owned journal before excluding its readiness item.
        # Unrelated/corrupt operations remain ordinary blockers.
        items = []
        open_operations = []
        for owned in allowed:
            history = self._history(owned)
            self._commands_for(history)
            terminal = _terminal_history(manager, owned)
            if terminal is not None:
                from vcs_core._world_operation_journal import OperationJournalStore

                # Validate a terminal's exact stale-open target before exempting
                # that blocker. Admission itself must remain read-only.
                OperationJournalStore(manager.world_store.repo).prepare_cleanup_stale_open_ref(
                    owned, terminal_family=terminal.family
                )
            if operation_journal_ref("open", owned) in manager.world_store.repo.references:
                open_operations.append(owned)
                items.append(
                    "operation_journal:"
                    + operation_journal_ref("open", owned).split("/")[-2]
                    + ":"
                    + operation_journal_ref("open", owned).split("/")[-1]
                )
        owner._ensure_runtime_mutation_allowed(
            "prepare binding publication",
            scope_selector=scope.ref,
            runtime_admission_context=RuntimeAdmissionContext(allowed_blocker_item_ids=tuple(items)),
        )
        return tuple(open_operations)

    def _driver(self, binding: str) -> tuple[ResolvedDriverBinding, str]:
        commands = dict(self._policy.commands)
        if binding not in commands:
            raise PermissionError("binding is outside publication authority")
        resolved = self._owner._binding_contracts.resolve_driver(binding)
        driver = resolved.driver
        if not resolved.schema.capabilities.selectable or getattr(driver, "lifecycle_class", None) != "evidence":
            raise PermissionError("prepared publication requires selectable evidence drivers")
        command = commands[binding]
        if command not in resolved.command_contracts:
            raise ValueError("configured publication command is unavailable")
        self._owner._world_storage().store(self._driver_attribute(resolved, "store_id"))
        return resolved, command

    @staticmethod
    def _driver_attribute(resolved: ResolvedDriverBinding, name: str) -> str:
        value = getattr(resolved.driver, name, None)
        if type(value) is not str or not value:
            raise ValueError(f"publication driver requires {name}")
        return value

    def _command_identity(self, commands: tuple[tuple[str, str], ...]) -> list[list[str]]:
        values = []
        for binding, command in commands:
            resolved, _ = self._driver(binding)
            identity = self._owner._world_storage().store(self._driver_attribute(resolved, "store_id")).identity
            values.append(
                [
                    binding,
                    command,
                    resolved.driver.driver_id,
                    resolved.driver.driver_version,
                    identity.store_id,
                    identity.resource_id,
                    self._driver_attribute(resolved, "role"),
                ]
            )
        return values

    def begin(
        self,
        operation_id: str,
        *,
        expected_world_oid: str | None,
        request_bytes: bytes,
        without_preparation: bool = False,
    ) -> BindingPublicationReceipt:
        """Admit complete input once, before staging; retries only inspect identical input."""
        reference = self._ref(operation_id)
        commands = self._policy.without_preparation if without_preparation else self._policy.commands
        if type(without_preparation) is not bool or commands is None:
            raise PermissionError("publication profile is outside host configuration")
        if expected_world_oid is not None and (
            type(expected_world_oid) is not str or re.fullmatch(r"[0-9a-f]{40}", expected_world_oid) is None
        ):
            raise ValueError("expected world must be an exact OID or null")
        if type(request_bytes) is not bytes or len(request_bytes) > 16 * 1024 * 1024:
            raise ValueError("publication input must be bounded immutable bytes")
        owner = self._owner
        with owner._lock, owner._patch_manager.guard(), owner._world_storage()._publication_ownership.hold():
            manager = owner._world_storage()
            if any(
                operation_journal_ref(family, reference) in manager.world_store.repo.references
                for family in ("open", "closed", "archived")
            ):
                prior = self._history(reference)
                if (
                    self._commands_for(prior) != commands
                    or prior.tip.request_bytes != request_bytes
                    or prior.tip.payload["input_world_oid"] != expected_world_oid
                ):
                    raise ValueError("publication operation ID reused for changed input")
                return self.inspect(reference)
            pending = self._admit()
            if len(pending) >= 8:
                raise RuntimeError(
                    "publication owner is busy. Inspect and finish an existing operation "
                    f"({', '.join(sorted(pending))}) before retrying"
                )
            if owner.world_oid() != expected_world_oid:
                raise ValueError("stale publication input world")
            bootstrap = None if without_preparation else configured_bootstrap(owner)
            if self._policy.without_preparation is not None and not without_preparation and bootstrap is None:
                raise PermissionError("primary publication profile requires bootstrap authority")
            if bootstrap is not None and bootstrap["artifact_binding"] in dict(self._policy.without_preparation or ()):
                raise PermissionError("preparation artifact cannot belong to unprepared profile")
            manager.open_operation_journal(
                operation_id=reference,
                operation_kind=_KIND,
                target_ref=owner.ground.ref,
                input_world_oid=expected_world_oid,
                request_bytes=request_bytes,
                causal_links={
                    "publication": {
                        "context_id": self._context,
                        "workspace": str(Path(owner._repo_path).resolve()),
                        "commands": self._command_identity(commands),
                        "preparation": bootstrap,
                    }
                },
            )
            self._live.add(reference)
            return self.inspect(reference)

    def read_request(self, reference: str) -> bytes:
        """Read exact admitted input without granting resumption or worker authority."""
        value = self._history(reference).tip.request_bytes
        assert value is not None
        return value

    def read_input_snapshot(self, reference: str) -> BindingSnapshot:
        """Retain the recorded input world's configured bindings for consumer composition."""
        from vcs_core._binding_snapshot import BindingSnapshot

        history = self._history(reference)
        bindings = tuple(row[0] for row in history.tip.payload["causal_links"]["publication"]["commands"])
        return BindingSnapshot(self._owner._world_storage(), history.tip.payload["input_world_oid"], bindings)

    def retained_operations(self) -> tuple[BindingPublicationReceipt, ...]:
        """Observe owned journals, including terminal cleanup obligations, without resuming.

        Use the journal's operation identity, not encoded ref path components. The
        ordinary immutable-history reader handles concurrent terminal movement.
        """
        self._check_context()
        return tuple(
            self.inspect(ref)
            for ref in sorted(_publication_refs(self._owner))
            if ref.startswith(f"publication:v1:{self._context}:")
        )

    def inspect(self, reference: str) -> BindingPublicationReceipt:
        """Observe authority ancestry and journal state without advancing or cleaning refs."""
        history = self._history(reference)
        tip = history.tip.payload
        manager = self._owner._world_storage()
        world = tip.get("world_oid")
        stale_open = (
            history.family != "open" and operation_journal_ref("open", reference) in manager.world_store.repo.references
        )
        published = history.family == "closed" or (
            world is not None and _authority_ref_protects_world(manager, tip["target_ref"], world)
        )
        if published:
            assert isinstance(world, str)
            outcome = "published" if history.family == "closed" and not stale_open else "published_recovery_required"
            heads = tuple(sorted((h.binding, h.head) for h in manager.read_world(world).snapshot.heads))
        else:
            world, heads = None, ()
            outcome = tip.get("error", "refused") if tip["status"] in {"failed", "archived"} else "pending"
            if tip["status"] in {"finalized", "world_committed", "publishing", "published"}:
                outcome = "recovery_required"
            if outcome not in {"cancelled", "conflict", "refused", "pending", "recovery_required"}:
                outcome = "refused"
        return BindingPublicationReceipt(
            reference,
            tip["request"]["digest"],
            history.tip.oid,
            tip["status"],
            outcome,
            world,
            heads,
            stale_open or outcome in {"published_recovery_required", "recovery_required"} or tip["status"] == "failed",
        )

    def _candidate(self, reference: str, binding: str) -> PreparedCandidateTupleRecord | None:
        manager = self._owner._world_storage()
        resolved, _command = self._driver(binding)
        store = manager.store(self._driver_attribute(resolved, "store_id"))
        ref = candidate_ref(reference, binding, "primary")
        if ref not in store.repo.references:
            return None
        head = str(store.repo.references[ref].target)
        candidate = CandidateRevision(
            reference, binding, "primary", store.identity.store_id, store.identity.resource_id, head, ref
        )
        provenance, commit = store.prepared_candidate_records(
            candidate, evidence_resolver=manager.world_store.resolve_evidence_ref
        )
        base = self._history(reference).tip.payload["input_world_oid"]
        previous = None if base is None else manager.read_world(base).snapshot.by_binding().get(binding)
        parents = () if previous is None else (previous.head,)
        if provenance.parent_heads != parents or provenance.plan.base_heads != parents:
            raise ValueError("candidate parents disagree with admitted input world")
        if (provenance.transition.driver, provenance.transition.driver_version) != (
            resolved.driver.driver_id,
            resolved.driver.driver_version,
        ):
            raise ValueError("candidate driver identity disagrees with admitted command")
        return PreparedCandidateTupleRecord(
            candidate, provenance.transition, provenance.plan, provenance.preparation, commit
        )

    def read_staged_binding(
        self, reference: str, binding: str, *, image_refs: tuple[FileImageRef, ...] = ()
    ) -> StagedBindingRevision | None:
        """Read one candidate, optionally verifying images in that exact revision.

        Semantic image refs select content, never authorize it. Every call re-checks
        the candidate ref, identity, parents and driver, and re-reads manifests.
        Content verdicts over the exact immutable revision may be reused within one
        store instance; returned coordinates carry no reusable grant.
        """
        from vcs_core._file_image import FileImageRef
        from vcs_core._image_request import StoredFileImage

        if type(image_refs) is not tuple or len(image_refs) > 2 or any(type(i) is not FileImageRef for i in image_refs):
            raise ValueError("binding read requires at most two exact image references")
        if binding not in dict(self._commands_for(self._history(reference))):
            raise PermissionError("binding is outside publication authority")
        item = self._candidate(reference, binding)
        if item is None:
            return None
        candidate = item.candidate
        staged = StagedBindingRevision(
            reference,
            binding,
            candidate.store_id,
            candidate.resource_id,
            candidate.head,
            self._owner._world_storage().store(candidate.store_id).read_revision_payload(candidate.head),
        )
        if image_refs:
            images = tuple(
                StoredFileImage(
                    ref,
                    staged.store_id,
                    staged.resource_id,
                    staged.head,
                    f"data/images/{ref.digest[7:]}/manifest.json",
                )
                for ref in image_refs
            )
            self._verify_staged_images(staged, images)
        return staged

    def read_staged_images(
        self, reference: str, binding: str, images: tuple[StoredFileImage, ...]
    ) -> tuple[FileImageManifest, ...]:
        """Verify retained image bytes without renewing preparation authority."""
        from vcs_core._image_request import StoredFileImage

        if (
            type(images) is not tuple
            or not 1 <= len(images) <= 2
            or any(type(i) is not StoredFileImage for i in images)
        ):
            raise ValueError("image read requires one or two exact stored image citations")
        staged = self.read_staged_binding(reference, binding)
        if staged is None:
            raise ValueError("image read requires the operation's staged artifact")
        return self._verify_staged_images(staged, images)

    def _verify_staged_images(
        self, staged: StagedBindingRevision, images: tuple[StoredFileImage, ...]
    ) -> tuple[FileImageManifest, ...]:
        """Consume only coordinates resolved by the enclosing public read."""
        from vcs_core._stored_file_image import read_manifest, verify_image_entries

        for image in images:
            if (image.store_id, image.resource_id, image.head) != (staged.store_id, staged.resource_id, staged.head):
                raise PermissionError("image citation is outside the operation's staged artifact")
        manager = self._owner._world_storage()
        manifests = tuple(read_manifest(manager, image) for image in images)
        for image, manifest in zip(images, manifests, strict=True):
            verify_image_entries(manager, image, manifest)
        return manifests

    def staged_bindings(self, reference: str) -> tuple[str, ...]:
        """Observe possible owned staging for status; this does not validate candidate bytes.

        Call read_staged_binding before consuming a candidate. Status callers
        may conservatively retain cleanup responsibility without rehashing an
        entire runtime image on every inspection or cancellation.
        """
        commands = self._commands_for(self._history(reference))
        manager = self._owner._world_storage()
        present = []
        for binding, _command in commands:
            resolved, _ = self._driver(binding)
            store = manager.store(self._driver_attribute(resolved, "store_id"))
            if candidate_ref(reference, binding, "primary") in store.repo.references:
                present.append(binding)
        return tuple(present)

    def stage_binding_revision(self, reference: str, binding: str, *, params: dict[str, Any]) -> StagedBindingRevision:
        """Run real command admission and driver preparation, retaining an unselected candidate."""
        from vcs_core._vcscore_runtime import _normalize_and_admit_driver_command_params

        owner = self._owner
        with owner._lock, owner._patch_manager.guard(), owner._world_storage()._publication_ownership.hold():
            self._admit(reference)
            history = self._history(reference)
            self._require_preparation(reference)
            if binding not in dict(self._commands_for(history)):
                raise PermissionError("binding is outside publication authority")
            if history.tip.payload["status"] != "opened":
                raise ValueError("publication no longer accepts staging")
            if reference not in self._live:
                raise PermissionError("explicitly resume the operation before staging after owner loss")
            if self._candidate(reference, binding) is not None:
                raise ValueError("binding already staged; read its retained candidate")
            resolved, command = self._driver(binding)
            manager = owner._world_storage()
            base = history.tip.payload["input_world_oid"]
            heads = {} if base is None else manager.read_world(base).snapshot.by_binding()
            previous = heads.get(binding)
            store = manager.store(self._driver_attribute(resolved, "store_id"))
            if previous is not None and (previous.store_id, previous.resource_id) != (
                store.identity.store_id,
                store.identity.resource_id,
            ):
                raise ValueError("captured binding identity disagrees with installed driver")
            parents = () if previous is None else (previous.head,)
            normalized = _normalize_and_admit_driver_command_params(
                owner,
                resolved.driver,
                resolved.command_contracts[command],
                scope=owner.ground,
                params=params,
                command_param_source="native",
            )
            context = DriverContext(
                operation_id=reference,
                binding=binding,
                role=self._driver_attribute(resolved, "role"),
                store_identity=store.identity,
                base_heads=parents,
            )
            result = dispatch_driver(
                resolved.driver,
                context,
                CommandRequest(command=command, params=normalized),
                capabilities=resolved.schema.capabilities,
            )
            manager.create_prepared_driver_candidate_bundle(
                store.identity.store_id,
                operation_id=reference,
                binding=binding,
                result=result,
                driver_id=resolved.driver.driver_id,
                driver_version=resolved.driver.driver_version,
                parents=parents,
            )
            staged = self.read_staged_binding(reference, binding)
            assert staged is not None
            return staged

    def publish_prepared_bindings(self, reference: str) -> BindingPublicationReceipt:
        """Finalize the complete configured binding set, then publish against the recorded base."""
        owner = self._owner
        with owner._lock, owner._patch_manager.guard(), owner._world_storage()._publication_ownership.hold():
            self._admit(reference)
            history = self._history(reference)
            self._require_preparation(reference)
            commands = self._commands_for(history)
            if reference not in self._live and history.tip.payload["status"] in {"opened", "prepared"}:
                raise PermissionError("explicitly resume the operation before publication after owner loss")
            if history.tip.payload["status"] == "opened":
                base = history.tip.payload["input_world_oid"]
                manager = owner._world_storage()
                heads = {} if base is None else manager.read_world(base).snapshot.by_binding()
                builder = OperationFinalBuilder(reference)
                for binding, _command in commands:
                    item = self._candidate(reference, binding)
                    if item is None:
                        raise ValueError("publication requires every configured candidate")
                    candidate = item.candidate
                    role = self._driver_attribute(self._driver(binding)[0], "role")
                    selection = CandidateSelection(candidate, item.candidate_commit, item)
                    builder.select_candidate_plan(
                        plan=manager.plan_candidate_selection(
                            operation_id=reference,
                            selection=selection,
                            role=role,
                        )
                    )
                    heads[binding] = manager.substrate_head(
                        candidate.store_id, binding=binding, head=candidate.head, role=role
                    )
                for binding, head in heads.items():
                    if binding not in dict(commands):
                        assert base is not None
                        builder.select_unchanged(
                            plan=manager.plan_unchanged_selection(
                                operation_id=reference,
                                head=head,
                                input_world_oid=base,
                            )
                        )
                transition: dict[str, Any] = {
                    "schema": WORLD_TRANSITION_SCHEMA,
                    "operation_id": reference,
                    "parent_worlds": [] if base is None else [base],
                }
                if base is not None:
                    transition["input_world"] = base
                prepared = builder.build_prepared(
                    operation_kind=_KIND,
                    target_ref=history.tip.payload["target_ref"],
                    input_world_oid=base,
                    snapshot=WorldSnapshot(tuple(heads.values())),
                    transition=transition,
                    parents=() if base is None else (base,),
                )
                manager.record_operation_prepared(reference, prepared=prepared)
            try:
                if self._history(reference).tip.payload["status"] == "prepared":
                    owner._world_storage().record_operation_finalized(reference)
            except Exception:
                observed = self.inspect(reference)
                if observed.state == "prepared":
                    raise
                return observed
            return self._complete(reference)

    def _complete(self, reference: str) -> BindingPublicationReceipt:
        manager = self._owner._world_storage()
        history = self._history(reference)
        if history.tip.payload["status"] in {"failed", "archived"}:
            archive_failed_operation(manager, reference)
        if history.tip.payload["status"] in {"finalized", "world_committed", "publishing", "published", "closed"}:
            try:
                report = complete_committed_operation(manager, reference)
            except Exception:  # noqa: BLE001 — any exception across CAS can mean a lost success response
                # The call may have advanced authority before losing its reply.
                # Keep all intent and custody and report the observable outcome.
                return self.inspect(reference)
            # An interrupted or stale attempt never rebases. Inspect authority
            # before recording definite conflict; exceptions remain uncertain.
            if (
                not report.ok
                and self.inspect(reference).outcome == "recovery_required"
                and self._owner.world_oid() != history.tip.payload["input_world_oid"]
            ):
                manager.fail_operation_journal(reference, error="conflict")
                manager.archive_operation_journal(reference)
        receipt = self.inspect(reference)
        if receipt.state in {"closed", "archived"}:
            self._live.discard(reference)
        return receipt

    def resume(self, reference: str) -> BindingPublicationReceipt:
        """Explicitly admit this exact operation after restart; never resume unrelated work."""
        owner = self._owner
        with owner._lock, owner._patch_manager.guard(), owner._world_storage()._publication_ownership.hold():
            self._admit(reference)
            if self._history(reference).tip.payload["status"] in {"opened", "prepared"}:
                self._require_preparation(reference)
            if self._history(reference).family == "open":
                self._live.add(reference)
            return self._complete(reference)

    def cancel(self, reference: str) -> BindingPublicationReceipt:
        """Cancel only before durable finalization; late cancellation cannot undo publication."""
        return self._abort(reference, "cancelled")

    def refuse(self, reference: str) -> BindingPublicationReceipt:
        """Retain pre-finalization refusal distinctly from client cancellation."""
        return self._abort(reference, "refused")

    def _abort(self, reference: str, outcome: str) -> BindingPublicationReceipt:
        owner = self._owner
        with owner._lock, owner._patch_manager.guard(), owner._world_storage()._publication_ownership.hold():
            self._admit(reference)
            history = self._history(reference)
            if history.tip.payload["status"] in {"opened", "prepared"}:
                manager = owner._world_storage()
                manager.fail_operation_journal(reference, error=outcome)
                manager.archive_operation_journal(reference)
                self._live.discard(reference)
            return self.inspect(reference)


def issue_binding_publication_capability(
    owner: VcsCore, requested: BindingPublicationPolicy
) -> PreparedBindingsCapability:
    """Issue or reuse only the owning host's exact configured capability, under its lock."""
    with owner._lock:
        configured = owner._publication_policy
        if configured is None or configured is not requested or type(requested) is not BindingPublicationPolicy:
            raise PermissionError("binding publication requires the configured host policy")
        if owner._publication_capability is None:
            owner._publication_capability = PreparedBindingsCapability(owner, requested, issuer=_ISSUER)
        return owner._publication_capability
