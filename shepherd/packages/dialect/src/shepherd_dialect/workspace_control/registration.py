"""The sole captured-task registration owner: admission, preparation, publication and recovery.

Prepared records are normative contracts; clean preparation is an observation, not trusted
introspection. Ordinary ingress and recovery share the existing core publication journal.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from threading import RLock
from typing import TYPE_CHECKING, Any

from vcs_core.file_images import CapturedFileImage, FileImageRef, file_image_content
from vcs_core.runtime_api import (
    BindingPublicationPolicy,
    BindingSnapshot,
    PreparationBootstrapPolicy,
    PreparationCancellation,
    PreparationCapability,
    PreparationImageRequest,
    PreparationRequest,
    StoredFileImage,
    VcsCore,
    validate_preparation_images,
)

from shepherd_dialect.workspace_control._prepared_json import canonical_bytes
from shepherd_dialect.workspace_control.drivers import LedgerWriteAuthority, require_ledger_write_authority
from shepherd_dialect.workspace_control.ledger_contracts import (
    TASK_ARTIFACT_BINDING,
    TASK_LEDGER_BINDING,
)
from shepherd_dialect.workspace_control.preparation_attempts import (
    PreparationAttempt,
    PreparedDeclarationAttempts,
    read_preparation_attempt,
)
from shepherd_dialect.workspace_control.preparation_runtime import runtime_platform, validate_task_import_names
from shepherd_dialect.workspace_control.prepared_admin import bounded_bytes, digest
from shepherd_dialect.workspace_control.prepared_contracts import (
    DERIVE_CEILING_INTENT,
    PREPARE_DECLARATION_SCHEMA,
    PREPARE_DERIVED_DECLARATION_SCHEMA,
    PreparedTaskContract,
    admit_prepared_declaration,
    derive_prepared_ceiling,
)
from shepherd_dialect.workspace_control.prepared_retention import validate_retained_ledger
from shepherd_dialect.workspace_control.prepared_task_records import (
    ARTIFACT_ENVELOPE_SCHEMA,
    ARTIFACT_REF_SCHEMA,
    ARTIFACT_SCHEMA,
    ATTESTATION_SCHEMA,
    LEDGER_SCHEMA,
    WRITER_NAME,
    PreparedTaskArtifact,
    PreparedTaskAttestation,
    PreparedTaskLock,
    PreparedTaskVersion,
    declaration_inputs,
    declaration_record,
    prepared_task_lock,
    procedure_digest,
    validate_artifact_envelope,
)
from shepherd_dialect.workspace_control.registration_records import (
    ADMITTED_SCHEMA,
    AGENT_REQUEST_SCHEMA,
    CEILING_INTENT_DERIVE,
    CEILING_INTENT_EXPLICIT,
    CEILING_INTENT_LITERAL,
    CEILING_PROVENANCE_METADATA_KEY,
    RECEIPT_SCHEMA,
    AdmittedRegistration,
    RegistrationReceipt,
    RegistrationRequest,
    bootstrap_projection,
)
from shepherd_dialect.workspace_control.task_records import (
    ResolvedTaskNode,
    TaskDependencySpec,
    TaskRevisionSpec,
)

if TYPE_CHECKING:
    from shepherd_dialect.workspace_control.workspace import TaskLibraryClient


def _derives_ceiling(data: dict[str, Any]) -> bool:
    return bool(data["ceiling_intent"] == CEILING_INTENT_DERIVE)


def _published_metadata(data: dict[str, Any], contract: PreparedTaskContract) -> dict[str, Any]:
    metadata = dict(data["metadata"])
    if _derives_ceiling(data):
        _policy, provenance = derive_prepared_ceiling(contract)
        metadata[CEILING_PROVENANCE_METADATA_KEY] = provenance
    elif data["ceiling_intent"] == CEILING_INTENT_EXPLICIT:
        metadata[CEILING_PROVENANCE_METADATA_KEY] = CEILING_INTENT_EXPLICIT
    elif data["ceiling_intent"] != CEILING_INTENT_LITERAL:
        raise ValueError("unsupported registration ceiling intent")
    return metadata


def _preparation_envelope(data: dict[str, Any]) -> dict[str, object]:
    envelope: dict[str, object] = {
        "schema": PREPARE_DECLARATION_SCHEMA,
        "entrypoint": data["entrypoint"],
        "contract_schema": "shepherd.task_contract.v4",
        "value_schema": "shepherd.task_value.v1",
        "intrinsic_policy": data["intrinsic_policy"],
    }
    if _derives_ceiling(data):
        envelope.update(
            schema=PREPARE_DERIVED_DECLARATION_SCHEMA,
            ceiling_intent=DERIVE_CEILING_INTENT,
        )
    return envelope


class RegistrationBusyError(RuntimeError):
    """The single owner retains preparation or cleanup responsibility."""


class RegistrationPreparationOwner:
    """One TaskLibraryClient's embedded prepared-record and publication coordinator."""

    def __init__(
        self,
        client: TaskLibraryClient,
        *,
        publication: BindingPublicationPolicy,
        bootstrap: PreparationBootstrapPolicy | None,
        runtime: CapturedFileImage | None,
        ledger_authority: LedgerWriteAuthority,
    ) -> None:
        if client._registration_preparation is not None:
            raise ValueError("task library already has its registration owner")
        self.core: VcsCore = client.mg
        self.publication = self.core.binding_publication_capability(publication)
        self.policy = publication
        if publication.without_preparation is not None and publication.without_preparation != (
            (TASK_LEDGER_BINDING, "publish"),
        ):
            raise ValueError("declaration registration requires the exact ledger publication profile")
        if bootstrap is not None:
            self.core.preparation_bootstrap_record(bootstrap)
        require_ledger_write_authority(ledger_authority)
        if (bootstrap is not None and bootstrap.artifact_binding != TASK_ARTIFACT_BINDING) or publication.commands != (
            (TASK_ARTIFACT_BINDING, "put"),
            (TASK_LEDGER_BINDING, "publish"),
        ):
            raise ValueError("registration requires the exact artifact and ledger binding pair")
        if runtime is not None and (
            bootstrap is None
            or type(runtime) is not CapturedFileImage
            or runtime.manifest.ref != bootstrap.runtime_image
        ):
            raise ValueError("selected runtime does not match bootstrap authority")
        self._bootstrap, self.runtime, self.authority = bootstrap, runtime, ledger_authority
        self.attempt_root = publication.control_root / "dialect-attempts"
        self._control = RLock()
        self._running: dict[str, PreparationCancellation] = {}
        self._capabilities: dict[str, PreparationCapability] = {}
        client._registration_preparation = self

    @property
    def bootstrap(self) -> PreparationBootstrapPolicy:
        if self._bootstrap is None:
            raise PermissionError("Python preparation requires matching host configuration")
        return self._bootstrap

    def provision(self, bootstrap: PreparationBootstrapPolicy, runtime: CapturedFileImage) -> None:
        """Add the independently provisioned worker without replacing existing capabilities."""
        with self._control:
            if self._bootstrap is not None and bootstrap is not self._bootstrap:
                raise PermissionError("registration cannot replace an issued bootstrap")
            if runtime.manifest.ref != bootstrap.runtime_image or bootstrap.artifact_binding != TASK_ARTIFACT_BINDING:
                raise ValueError("runtime does not match the configured registration target")
            self.core.configure_registration_preparation(self.policy, bootstrap)
            self._bootstrap = bootstrap
            self.runtime = runtime

    def operation_reference(self, request: RegistrationRequest) -> str:
        """Name the operation before submission, including interrupted-submission recovery."""
        data = request.to_json()
        return f"publication:v1:{data['context_id']}:{hashlib.sha256(data['operation_id'].encode()).hexdigest()}"

    def _admitted(self, reference: str) -> AdmittedRegistration:
        admitted = AdmittedRegistration(self.publication.read_request(reference))
        if (
            self.operation_reference(admitted.request) != reference
            or admitted.digest != self.publication.inspect(reference).request_digest
        ):
            raise ValueError("registration journal and admitted identity disagree")
        recorded = self.publication.admitted_preparation(reference)
        expected = admitted.to_json()["bootstrap"]
        if expected is None:
            if recorded is not None or self.policy.without_preparation is None:
                raise ValueError("declaration changed publication profile")
        elif (
            recorded is None
            or recorded["artifact_binding"] != TASK_ARTIFACT_BINDING
            or {key: recorded[key] for key in expected} != expected
        ):
            raise ValueError("admission disagrees with recorded preparation")
        with self.publication.read_input_snapshot(reference) as snapshot:
            if admitted.request.to_json()["expected_world_oid"] != snapshot.world_oid:
                raise ValueError("admission changed the input world")
        return admitted

    def _attempt(self, admitted: AdmittedRegistration) -> PreparationAttempt | None:
        request = admitted.request.to_json()
        attempt = read_preparation_attempt(self.attempt_root, request["operation_id"])
        if (
            attempt is not None
            and attempt.mechanism_ref is not None
            and attempt.mechanism_ref.split(":")[2] != request["context_id"]
        ):
            raise ValueError("dialect attempt belongs to another context")
        return attempt

    @staticmethod
    def _process_clean(attempt: PreparationAttempt | None) -> bool:
        return attempt is not None and (
            (attempt.state == "closed" and attempt.mechanism_result is None)
            or (attempt.mechanism_result is not None and attempt.mechanism_result.cleanup.state == "clean")
        )

    def inspect(self, reference: str, *, expected_request: RegistrationRequest | None = None) -> RegistrationReceipt:
        """Observe retained facts only. A failed submit may have reused a different request's ID."""
        admitted = self._admitted(reference)
        if expected_request is not None and admitted.request.canonical_bytes != expected_request.canonical_bytes:
            raise ValueError("registration operation belongs to a different request")
        observed = self.publication.inspect(reference)
        attempt = None if admitted.request.is_agent else self._attempt(admitted)
        staged = not admitted.request.is_agent and TASK_ARTIFACT_BINDING in self.publication.staged_bindings(reference)
        pending = (staged or attempt is not None) and not (
            self._process_clean(attempt)
            and attempt is not None
            and attempt.image_cleanup is not None
            and attempt.image_cleanup.state == "clean"
        )
        outcome = observed.outcome
        if pending and outcome == "pending" and reference not in self._running:
            outcome = "recovery_required"
        return RegistrationReceipt.from_json(
            {
                "schema": RECEIPT_SCHEMA,
                "operation_ref": reference,
                "request_digest": admitted.digest,
                "journal_oid": observed.journal_oid,
                "state": observed.state,
                "outcome": outcome,
                "world_oid": observed.world_oid,
                "selected_heads": dict(observed.selected_heads),
                "cleanup_pending": observed.cleanup_pending or pending,
            }
        )

    def submit(self, request: RegistrationRequest) -> RegistrationReceipt:
        """Admit complete canonical input once; repeat submission is read-only."""
        if type(request) is not RegistrationRequest:
            raise ValueError("registration requires canonical client input")
        data = request.to_json()
        reference = self.operation_reference(request)
        with self._control:
            operations = self.publication.retained_operations()
            if any(item.operation_ref == reference for item in operations):
                if self._admitted(reference).request.canonical_bytes != request.canonical_bytes:
                    raise ValueError("registration operation ID reused for changed input")
                return self.inspect(reference)
            self._available(operations=operations, admission_only=True)
            if data["context_id"] != self.publication.context_id:
                raise PermissionError("registration input belongs to another context")
            agent = request.is_agent
            with self.core.read_binding_snapshot((TASK_LEDGER_BINDING, TASK_ARTIFACT_BINDING)) as snapshot:
                if snapshot.world_oid != data["expected_world_oid"]:
                    raise ValueError("stale registration input world")
                self._preflight(data, snapshot)
                bootstrap = None
                if not agent:
                    self.core.preparation_bootstrap_record(self.bootstrap)
                    if self.runtime is None:
                        raise ValueError("new admission requires explicitly captured runtime bytes")
                    manifest = request.captured_image().manifest
                    validate_preparation_images(self.bootstrap, self.runtime.manifest, manifest)
                    validate_task_import_names(self.runtime.manifest, manifest)
                    bootstrap = bootstrap_projection(self.bootstrap)
                admitted = AdmittedRegistration.from_json(
                    {"schema": ADMITTED_SCHEMA, "input": data, "bootstrap": bootstrap}
                )
                self.publication.begin(
                    data["operation_id"],
                    expected_world_oid=snapshot.world_oid,
                    request_bytes=admitted.canonical_bytes,
                    without_preparation=agent,
                )
            return self.inspect(reference)

    def _available(self, *, exclude: str | None = None, operations: Any = None, admission_only: bool = False) -> None:
        if not admission_only and self._running and exclude not in self._running:
            raise RegistrationBusyError(
                f"registration owner already has a running preparation. Wait for {next(iter(self._running))} to finish"
            )
        for observed in self.publication.retained_operations() if operations is None else operations:
            if observed.operation_ref == exclude:
                continue
            if admission_only and observed.operation_ref in self._running and observed.outcome == "pending":
                continue
            if self.inspect(observed.operation_ref).to_json()["cleanup_pending"]:
                raise RegistrationBusyError(
                    "registration owner retains unresolved preparation cleanup. "
                    f"Resume the existing operation with ws.tasks.resume_registration({observed.operation_ref!r})"
                )

    @staticmethod
    def _ledger(snapshot: BindingSnapshot) -> tuple[dict[str, Any], str | None]:
        selected = snapshot.read_selected(TASK_LEDGER_BINDING)
        return (
            (validate_retained_ledger(selected.payload), selected.head)
            if selected is not None
            else ({"schema": LEDGER_SCHEMA, "tasks": {}}, None)
        )

    def identical_active(self, request: RegistrationRequest) -> PreparedTaskVersion | None:
        """Reuse only a complete active definition in this workspace and target.

        A new create request may ignore transport IDs. The pending-operation
        path in submit still compares every original byte, including the world.
        """
        data = request.to_json()
        if data["base_version"] is not None:
            return None
        if data["context_id"] != self.publication.context_id:
            raise PermissionError("registration input belongs to another context")
        with self.core.read_binding_snapshot((TASK_LEDGER_BINDING,)) as snapshot:
            if snapshot.world_oid != data["expected_world_oid"]:
                raise ValueError("stale registration input world")
            ledger, _ = self._ledger(snapshot)
            versions = ledger["tasks"].get(data["task_id"], ())
            for raw in versions:
                if raw["status"] != "active":
                    continue
                current = PreparedTaskVersion.from_json(raw)
                if (current.kind == "agent") != request.is_agent:
                    raise ValueError("changing task implementation kind requires a new task name")
                if (
                    bounded_bytes(current.metadata) != bounded_bytes(_published_metadata(data, current.contract))
                    or current.lock.to_json()["revision"]["declared_dependencies"] != data["declared_dependencies"]
                    or current.derived_from != tuple(data["provenance"]["derived_from"] or ())
                ):
                    break
                if request.is_agent:
                    if current.contract == PreparedTaskContract.from_json(data["contract"]):
                        return current
                    break
                implementation = current.artifact.to_json()
                target = self.bootstrap.to_json()
                if (
                    implementation["entrypoint"] == data["entrypoint"]
                    and implementation["task_image"] == request.captured_image().manifest.ref.to_json()
                    and implementation["environment"] == data["environment"]
                    and implementation["runtime_image"] == target["runtime_image"]
                    and implementation["launch"] == target["launch"]
                    and implementation["platform"]["system_profile"] == target["profile"]
                    and (
                        _derives_ceiling(data)
                        or data["intrinsic_policy"] == current.contract.to_json()["intrinsic_policy"]
                    )
                ):
                    return current
            if versions:
                raise ValueError(
                    f"task {data['task_id']!r} already exists with a different definition. Use update with the exact active base version"
                )
        return None

    def _preflight(self, data: dict[str, Any], snapshot: BindingSnapshot) -> None:
        ledger, _head = self._ledger(snapshot)
        selected_artifact = snapshot.read_selected(TASK_ARTIFACT_BINDING)
        if selected_artifact is not None:
            validate_artifact_envelope(selected_artifact.payload)
        tasks = ledger["tasks"]
        versions = tasks.get(data["task_id"], [])
        base = data["base_version"]
        if data["task_id"] == WRITER_NAME:
            from shepherd_dialect.workspace_control.agent_spec import writer_spec

            if (
                canonical_bytes(data.get("contract")) != writer_spec().contract.canonical_bytes
                or base is not None
                or data["declared_dependencies"]
                or data["provenance"]["derived_from"]
                or data["metadata"]
            ):
                raise ValueError("the workspace writer name is reserved")
        if versions and (versions[0]["lock"]["kind"] == "agent") != (data["schema"] == AGENT_REQUEST_SCHEMA):
            raise ValueError("changing task implementation kind requires a new task name")
        if base is None and versions:
            raise ValueError(
                "task creation requires an absent task identity, use update with the exact active base version"
            )
        if base is not None:
            active = next((v["lock"]["node"]["version"] for v in versions if v["status"] == "active"), None)
            if base != active:
                remedy = (
                    f"Review {data['task_id']}@{active} before updating"
                    if active is not None
                    else f"No active version of {data['task_id']!r} exists"
                )
                raise ValueError(f"task update requires the exact active base version, received {base!r}. {remedy}")
        for dependency in data["declared_dependencies"].values():
            candidates = tasks.get(dependency["task_id"], [])
            selector = dependency["selector"]
            matches = [
                v
                for v in candidates
                if (v["status"] == "active" if selector == "active" else v["lock"]["node"]["version"] == selector)
            ]
            if len(matches) != 1:
                raise ValueError("declared task dependency does not resolve in the captured snapshot")
        provenance = data["provenance"]
        for parent in provenance["derived_from"] or []:
            identity, version = parent.rsplit("@", 1)
            if not any(v["lock"]["node"]["version"] == version for v in tasks.get(identity, [])):
                raise ValueError("derivation cites a missing captured task version")

    def _image_request(
        self, reference: str, admitted: AdmittedRegistration, *, verify_images: bool = False
    ) -> PreparationImageRequest:
        data = admitted.to_json()
        image_refs = (
            (FileImageRef(**data["bootstrap"]["runtime_image"]), admitted.request.captured_image().manifest.ref)
            if verify_images
            else ()
        )
        staged = self.publication.read_staged_binding(reference, TASK_ARTIFACT_BINDING, image_refs=image_refs)
        if staged is None:
            raise ValueError("registration has no staged artifact")
        artifact = validate_artifact_envelope(staged.payload)
        spec = artifact.to_json()
        if (spec["runtime_image"], spec["task_image"], spec["launch"], spec["entrypoint"], spec["environment"]) != (
            data["bootstrap"]["runtime_image"],
            admitted.request.captured_image().manifest.ref.to_json(),
            data["bootstrap"]["launch"],
            data["input"]["entrypoint"],
            data["input"]["environment"],
        ):
            raise ValueError("staged artifact disagrees with admitted inputs")
        images = tuple(
            StoredFileImage(
                FileImageRef(**spec[key]),
                staged.store_id,
                staged.resource_id,
                staged.head,
                f"data/images/{spec[key]['digest'][7:]}/manifest.json",
            )
            for key in ("runtime_image", "task_image")
        )
        return PreparationImageRequest(
            data["input"]["operation_id"],
            images[0],
            images[1],
            profile=data["bootstrap"]["profile"],
        )

    def _capability(
        self, reference: str, admitted: AdmittedRegistration, images: PreparationImageRequest | None = None
    ) -> PreparationCapability:
        if bootstrap_projection(self.bootstrap) != admitted.to_json()["bootstrap"]:
            raise PermissionError("current bootstrap cannot replace recorded admission")
        if reference not in self._capabilities:
            self._capabilities[reference] = self.core.bind_registration_preparation(
                reference, images or self._image_request(reference, admitted), self.bootstrap
            )
        return self._capabilities[reference]

    def prepare_candidate(self, reference: str) -> RegistrationReceipt:
        """Produce retained records only. Explicit continuation never replays an existing attempt."""
        with self._control:
            admitted = self._admitted(reference)
            self._available(exclude=reference)
            if reference in self._running:
                raise RegistrationBusyError("registration preparation is already running")
            if admitted.request.is_agent:
                observed = self.publication.resume(reference)
                if (
                    observed.state == "opened"
                    and self.publication.read_staged_binding(reference, TASK_LEDGER_BINDING) is None
                ):
                    ledger, head = self._declaration_candidate(reference, admitted)
                    self.publication.stage_binding_revision(
                        reference,
                        TASK_LEDGER_BINDING,
                        params={"payload": ledger, "expected_head": head, "authority": self.authority},
                    )
                return self.inspect(reference)
            if bootstrap_projection(self.bootstrap) != admitted.to_json()["bootstrap"]:
                raise PermissionError("current bootstrap cannot replace recorded admission")
            self.core.preparation_bootstrap_record(self.bootstrap)
            observed = self.publication.resume(reference)
            if observed.state != "opened":
                return self.inspect(reference)
            if self.publication.read_staged_binding(reference, TASK_ARTIFACT_BINDING) is not None:
                # Existing claim or materialization is reconciled, never acquired again.
                return self.resume(reference)
            if self.runtime is None:
                raise ValueError("unstaged preparation requires captured runtime bytes")
            data = admitted.to_json()
            platform = runtime_platform()
            if platform["system_profile"] != data["bootstrap"]["profile"]:
                raise PermissionError("host runtime differs from the admitted preparation profile")
            artifact = PreparedTaskArtifact.from_json(
                {
                    "schema": ARTIFACT_SCHEMA,
                    "format": "python.image.v2",
                    "layout": "split-runtime.v1",
                    "entrypoint": data["input"]["entrypoint"],
                    "runtime_image": data["bootstrap"]["runtime_image"],
                    "task_image": admitted.request.captured_image().manifest.ref.to_json(),
                    "platform": platform,
                    "launch": data["bootstrap"]["launch"],
                    "environment": data["input"]["environment"],
                }
            )
            token = PreparationCancellation()
            self._running[reference] = token
        cap = None
        attempts = None
        attempt_id = data["input"]["operation_id"]
        try:
            with self._control, self.publication.read_input_snapshot(reference) as snapshot:
                artifact_base = snapshot.read_selected(TASK_ARTIFACT_BINDING)
                head = None if artifact_base is None else artifact_base.head
                content = file_image_content((self.runtime, admitted.request.captured_image()), base_head=head)
                envelope: dict[str, object] = {
                    "schema": ARTIFACT_ENVELOPE_SCHEMA,
                    "artifact_digest": artifact.digest,
                    "artifact_spec": artifact.to_json(),
                    "images": [
                        self.runtime.manifest.ref.to_json(),
                        admitted.request.captured_image().manifest.ref.to_json(),
                    ],
                }
                self.publication.stage_binding_revision(
                    reference,
                    TASK_ARTIFACT_BINDING,
                    params={
                        "payload": envelope,
                        "content": replace(content, manifest=envelope),
                        "expected_head": head,
                        "authority": self.authority,
                    },
                )
            cap = self._capability(reference, admitted)
            attempts = PreparedDeclarationAttempts(self.attempt_root, cap)
            attempts.begin_image(attempt_id, artifact_digest=artifact.digest)
            from shepherd_dialect.workspace_control._runtime_primer import prime_prepared_runtime

            image = self.core.lease_preparation_image(
                self._image_request(reference, admitted),
                cap,
                prime=lambda root: prime_prepared_runtime(root, self.bootstrap.profile),
                cancelled=lambda: token.cancelled,
            )
            envelope = _preparation_envelope(data["input"])
            launch = PreparationRequest(
                attempt_id,
                image,
                self.bootstrap.interpreter,
                self.bootstrap.bootstrap,
                self.bootstrap.import_paths,
                self.bootstrap.cwd,
                data["input"]["environment"],
                canonical_bytes(envelope),
                self.bootstrap.limits,
                profile=self.bootstrap.profile,
            )
            contract = attempts.prepare(
                launch,
                artifact_digest=artifact.digest,
                intrinsic_policy=data["input"]["intrinsic_policy"],
                cancellation=token,
            )
            with self._control:
                if not token.cancelled and self.publication.inspect(reference).state == "opened":
                    self._compose(reference, admitted, artifact, contract, attempts.read(attempt_id))
        except Exception:
            # Prevent later publication of a refused/incomplete declaration. The
            # attempt owner, not this terminal journal move, determines cleanup.
            with self._control:
                self.publication.refuse(reference)
            raise
        finally:
            try:
                if cap is not None:
                    cleanup = self.core.cleanup_preparation_image(cap.image_residue_ref(attempt_id), cap)
                    if attempts is not None and self._attempt(admitted) is not None:
                        if attempts.read(attempt_id).state == "image":
                            attempts.cleanup(attempt_id)
                        attempts.record_image_cleanup(attempt_id, cleanup)
            finally:
                with self._control:
                    self._running.pop(reference, None)
        return self.inspect(reference)

    def _compose(
        self,
        reference: str,
        admitted: AdmittedRegistration,
        artifact: PreparedTaskArtifact,
        contract: PreparedTaskContract,
        attempt: PreparationAttempt,
    ) -> None:
        result = attempt.mechanism_result
        if result is None or (result.outcome, result.returncode, result.cleanup.state) != ("exited", 0, "clean"):
            raise ValueError("record composition requires observed clean zero exit")
        if attempt.artifact_digest != artifact.digest:
            raise ValueError("preparation attempt cites another artifact")
        data = admitted.request.to_json()
        revision = TaskRevisionSpec(
            contract.digest,
            artifact.digest,
            {alias: TaskDependencySpec(**value) for alias, value in data["declared_dependencies"].items()},
        )
        attestation = PreparedTaskAttestation.from_json(
            {
                "schema": ATTESTATION_SCHEMA,
                "task_revision_digest": revision.digest,
                "source_kind": "client_submission",
                **data["provenance"],
                "derived_from": data["provenance"]["derived_from"] or [],
                "attestor_kind": "workspace_registry",
                "attestor_id": "shepherd.workspace-control",
                "capture": {
                    "artifact_digest": artifact.digest,
                    "capture_profile": "submitted-image-bytes.v1",
                    "source_kind": "submitted_image",
                    "source_identity": None,
                },
                "preparation": {
                    "declaration_inputs_digest": digest(
                        canonical_bytes(declaration_inputs(artifact, contract.to_json()["intrinsic_policy"]))
                    ),
                    "output_sha256": hashlib.sha256(result.stdout).hexdigest(),
                    "procedure_digest": procedure_digest(artifact),
                    "mechanism_profile": result.profile,
                    "observation": "exited_zero_and_clean",
                },
            }
        )
        with self.publication.read_input_snapshot(reference) as snapshot:
            ledger, head = self._ledger(snapshot)
            versions = ledger["tasks"].setdefault(data["task_id"], [])
            version = "v" + str(max((int(v["lock"]["node"]["version"][1:]) for v in versions), default=0) + 1)
            node = ResolvedTaskNode(
                data["task_id"], version, revision.digest, contract.digest, artifact.digest, attestation.digest
            )
            lock = prepared_task_lock(
                contract=contract, artifact=artifact, revision=revision, attestation=attestation, node=node
            )
            images = self._image_request(reference, admitted)
            artifact_ref = {
                "schema": ARTIFACT_REF_SCHEMA,
                "artifact_digest": artifact.digest,
                "runtime_image": images.runtime_image.to_json(),
                "task_image": images.task_image.to_json(),
            }
            for previous in versions:
                if previous["status"] == "active":
                    previous["status"] = "superseded"
            versions.append(
                {
                    "lock": lock.to_json(),
                    "artifact_ref": artifact_ref,
                    "base_version": data["base_version"],
                    "status": "active",
                    "metadata": _published_metadata(data, contract),
                }
            )
            self.publication.stage_binding_revision(
                reference,
                TASK_LEDGER_BINDING,
                params={"payload": ledger, "expected_head": head, "authority": self.authority},
            )

    def _declaration_candidate(
        self, reference: str, admitted: AdmittedRegistration
    ) -> tuple[dict[str, Any], str | None]:
        """Reconstruct the entire expected ledger using only admitted declaration bytes."""
        data = admitted.request.to_json()
        with self.publication.read_input_snapshot(reference) as snapshot:
            ledger, head = self._ledger(snapshot)
        versions = ledger["tasks"].setdefault(data["task_id"], [])
        version = "v" + str(max((int(v["lock"]["node"]["version"][1:]) for v in versions), default=0) + 1)
        contract = PreparedTaskContract.from_json(data["contract"])
        lock = declaration_record(
            name=data["task_id"],
            version=version,
            contract=contract,
            declared_dependencies=data["declared_dependencies"],
            derived_from=data["provenance"]["derived_from"] or [],
        )
        for previous in versions:
            if previous["status"] == "active":
                previous["status"] = "superseded"
        versions.append(
            {
                "lock": lock,
                "base_version": data["base_version"],
                "status": "active",
                "metadata": _published_metadata(data, contract),
            }
        )
        return ledger, head

    def read_candidate(self, reference: str) -> PreparedTaskLock:
        """Reconstruct from retained candidates and observed attempts without source imports."""
        admitted = self._admitted(reference)
        staged = self.publication.read_staged_binding(reference, TASK_LEDGER_BINDING)
        if staged is None:
            raise ValueError("registration has no prepared ledger candidate")
        ledger = validate_retained_ledger(staged.payload)
        data = admitted.request.to_json()
        item = ledger["tasks"][data["task_id"]][-1]
        lock = PreparedTaskLock.from_json(item["lock"])
        record = item["lock"]
        if admitted.request.is_agent:
            expected, _head = self._declaration_candidate(reference, admitted)
            if bounded_bytes(expected) != bounded_bytes(ledger):
                raise ValueError("candidate changed admitted declaration or unrelated versions")
            return lock
        images = self._image_request(reference, admitted, verify_images=True)
        if (item["artifact_ref"]["runtime_image"], item["artifact_ref"]["task_image"]) != (
            images.runtime_image.to_json(),
            images.task_image.to_json(),
        ):
            raise ValueError("candidate retrieval coordinates differ from staged image custody")
        attempt = self._attempt(admitted)
        if attempt is None or not self._process_clean(attempt) or attempt.mechanism_result is None:
            raise ValueError("candidate lacks retained clean preparation facts")
        output = attempt.mechanism_result.stdout
        contract = admit_prepared_declaration(
            output,
            intrinsic_policy=data["intrinsic_policy"],
            derive_policy=_derives_ceiling(data),
        )
        if (
            contract.to_json() != record["contract"]
            or hashlib.sha256(output).hexdigest() != record["attestation"]["preparation"]["output_sha256"]
            or attempt.artifact_digest != record["revision"]["artifact_digest"]
        ):
            raise ValueError("candidate disagrees with retained preparation observations")
        expected_provenance = {**data["provenance"], "derived_from": data["provenance"]["derived_from"] or []}
        if (
            item["metadata"] != _published_metadata(data, contract)
            or record["revision"]["declared_dependencies"] != data["declared_dependencies"]
            or any(record["attestation"][key] != expected_provenance[key] for key in expected_provenance)
        ):
            raise ValueError("candidate changed admitted dependency/provenance intent")
        with self.publication.read_input_snapshot(reference) as snapshot:
            original, _head = self._ledger(snapshot)
            versions = original["tasks"].setdefault(data["task_id"], [])
            version = "v" + str(max((int(v["lock"]["node"]["version"][1:]) for v in versions), default=0) + 1)
            if (
                item["base_version"] != data["base_version"]
                or record["node"]["version"] != version
                or item["status"] != "active"
            ):
                raise ValueError("candidate changed admitted base or version allocation")
            for previous in versions:
                if previous["status"] == "active":
                    previous["status"] = "superseded"
            versions.append(item)
            if bounded_bytes(original) != bounded_bytes(ledger):
                raise ValueError("candidate changed unrelated retained task versions")
        return lock

    def read_candidate_version(self, reference: str) -> PreparedTaskVersion:
        """Return the exact verified candidate entry, independent of later active selection."""
        lock = self.read_candidate(reference)
        staged = self.publication.read_staged_binding(reference, TASK_LEDGER_BINDING)
        if staged is None:
            raise ValueError("registration has no retained ledger candidate")
        ledger = validate_retained_ledger(staged.payload)
        versions = ledger["tasks"][lock.task_id]
        item = next(v for v in versions if v["lock"]["node"]["version"] == lock.version)
        version = PreparedTaskVersion.from_json(item)
        if version.lock.canonical_bytes != lock.canonical_bytes:
            raise ValueError("retained candidate changed during version readback")
        return version

    def publish_candidate(self, reference: str) -> RegistrationReceipt:
        """Verify and atomically select the exact retained artifact/ledger pair."""
        with self._control:
            observed = self.publication.inspect(reference)
            if observed.outcome != "pending":
                return self.inspect(reference)
            self.read_candidate(reference)
            self.publication.publish_prepared_bindings(reference)
            return self.inspect(reference)

    def cancel(self, reference: str) -> RegistrationReceipt:
        """Record cancellation promptly; cleanup uncertainty remains visible after archival."""
        with self._control:
            admitted = self._admitted(reference)
            if self._bootstrap is None and not admitted.request.is_agent:
                attempt = self._attempt(admitted)
                if (
                    attempt is not None
                    and not self._process_clean(attempt)
                    and self.publication.inspect(reference).state in {"opened", "prepared"}
                ):
                    raise RegistrationBusyError(
                        "restore matching preparation authority to reconcile process liveness before cancellation"
                    )
            self.publication.cancel(reference)
            if admitted.request.is_agent or self._bootstrap is None:
                return self.inspect(reference)
            if reference in self._running:
                self._running[reference].cancel()
                return self.inspect(reference)
            if bootstrap_projection(self.bootstrap) != self._admitted(reference).to_json()["bootstrap"]:
                return self.inspect(reference)
        return self.resume(reference)

    def resume(self, reference: str) -> RegistrationReceipt:
        """Reconcile the exact recorded attempt; never launch an existing claim again."""
        with self._control:
            admitted = self._admitted(reference)
            if admitted.request.is_agent:
                self.publication.resume(reference)
                return self.inspect(reference)
            if bootstrap_projection(self.bootstrap) != admitted.to_json()["bootstrap"]:
                raise PermissionError("current bootstrap cannot replace recorded admission")
            observed = self.publication.resume(reference)
            if reference in self._running:
                return self.inspect(reference)
            if self.publication.read_staged_binding(reference, TASK_ARTIFACT_BINDING) is None:
                return self.inspect(reference)
            cap = self._capability(reference, admitted)
            if self._attempt(admitted) is None:
                # Staging may have completed before the original owner recorded
                # image intent. Retain that exact image-only obligation; closure
                # forecloses a late acquisition without inventing a process result.
                staged = self.publication.read_staged_binding(reference, TASK_ARTIFACT_BINDING)
                assert staged is not None
                PreparedDeclarationAttempts(self.attempt_root, cap).begin_image(
                    admitted.request.to_json()["operation_id"],
                    artifact_digest=validate_artifact_envelope(staged.payload).digest,
                )
        attempt = self._attempt(admitted)
        assert attempt is not None
        attempts = PreparedDeclarationAttempts(self.attempt_root, cap)
        reconciled = attempts.cleanup(attempt.attempt_id)
        cleanup = self.core.cleanup_preparation_image(cap.image_residue_ref(attempt.attempt_id), cap)
        attempts.record_image_cleanup(attempt.attempt_id, cleanup)
        result = None if attempt.mechanism_ref is None else cap.read_result(attempt.mechanism_ref)
        if (
            observed.state == "opened"
            and reconciled.state == "closed"
            and (result is None or (result.outcome, result.returncode) != ("exited", 0))
        ):
            with self._control:
                self.publication.refuse(reference)
        if (
            result is not None
            and (result.outcome, result.returncode, result.cleanup.state) == ("exited", 0, "clean")
            and observed.state == "opened"
            and self.publication.read_staged_binding(reference, TASK_LEDGER_BINDING) is None
        ):
            try:
                artifact_stage = self.publication.read_staged_binding(reference, TASK_ARTIFACT_BINDING)
                assert artifact_stage is not None
                contract = admit_prepared_declaration(
                    result.stdout,
                    intrinsic_policy=admitted.request.to_json()["intrinsic_policy"],
                    derive_policy=_derives_ceiling(admitted.request.to_json()),
                )
                with self._control:
                    if self.publication.inspect(reference).state == "opened":
                        self._compose(
                            reference,
                            admitted,
                            validate_artifact_envelope(artifact_stage.payload),
                            contract,
                            replace(attempt, mechanism_result=result),
                        )
            except Exception:
                with self._control:
                    self.publication.refuse(reference)
                raise
        return self.inspect(reference)
