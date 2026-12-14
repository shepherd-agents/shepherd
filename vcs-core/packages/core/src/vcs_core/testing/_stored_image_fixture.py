"""Prepared-revision test staging, separate from production registration/publication."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core._image_request import StoredFileImage
from vcs_core._preparation_records import PREPARATION_PROFILE
from vcs_core._transition_kernel_records import (
    EvidenceRecord,
    EvidenceRef,
    LogicalTransition,
    PreparedRevisionPlan,
    RevisionPreparationRecord,
    ValidatedPayloadDescriptor,
)
from vcs_core._world_storage_installation import open_or_init_default_world_storage
from vcs_core._world_types import canonical_digest
from vcs_core.file_images import CapturedFileImage, FileImageManifest, capture_file_image, file_image_content
from vcs_core.store import Store

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from vcs_core.runtime_api import PreparationImageLease, PreparationPolicy, VcsCore


def capture_preparation_fixture(root: Path) -> tuple[CapturedFileImage, ...]:
    """Capture the reviewed fixture's runtime/task components without issuing custody."""
    captured = capture_file_image(root)
    components = []
    for prefix in ("runtime", "task"):
        entries = [
            entry
            for entry in captured.manifest.entries()
            if entry["path"] == "." or entry["path"] == prefix or entry["path"].startswith(prefix + "/")
        ]
        hashes = {entry["sha256"] for entry in entries if entry["kind"] == "file"}
        components.append(
            CapturedFileImage(
                FileImageManifest.from_entries(entries),
                tuple(blob for blob in captured.blobs if blob.path[6:] in hashes),
            )
        )
    return tuple(components)


def stored_preparation_fixture(
    root: Path,
    images: tuple[CapturedFileImage, ...],
    *,
    attempt_id: str = "one",
    profile: str = PREPARATION_PROFILE,
    prime: Callable[[Path], None] = lambda _root: None,
) -> tuple[VcsCore, PreparationPolicy, PreparationImageLease]:
    """Stage disposable images and acquire one real production lease for a test attempt.

    The runtime component goes to the shared runtime cache. The default primer does
    nothing; tests that exercise native first load pass a real one.
    """
    from vcs_core.file_images import combine_file_images
    from vcs_core.runtime_api import PreparationImageRequest, PreparationPolicy, VcsCore

    workspace = root / "workspace"
    refs = store_file_image_fixture(workspace, images)
    policy = PreparationPolicy(
        root / "controls", (combine_file_images(*(image.manifest for image in images)).ref.digest,), profile=profile
    )
    core = VcsCore(str(workspace), substrates=[], preparation_policy=policy)
    request = PreparationImageRequest(attempt_id, refs[0], refs[1], profile=profile)
    return (
        core,
        policy,
        core.lease_preparation_image(request, core.preparation_capability(policy, request), prime=prime),
    )


def store_file_image_fixture(workspace: Path, images: tuple[CapturedFileImage, ...]) -> tuple[StoredFileImage, ...]:
    """Stage real raw Git blobs with prepared sidecars; publish no selected world."""
    Store(str(workspace / ".vcscore"))
    manager = open_or_init_default_world_storage(workspace / ".vcscore")
    store = manager.store("store_shepherd_task_artifacts")
    content = file_image_content(images)
    payload = content.manifest
    operation_id = "image-fixture-" + canonical_digest(payload)[7:]
    payload_digest = canonical_digest(payload)
    record = EvidenceRecord(
        operation_id=operation_id,
        binding="shepherd.task-artifacts",
        store_id=store.identity.store_id,
        substrate_kind=store.identity.kind,
        ingress_kind="command",
        evidence_kind="command:image-fixture",
        payload_digest=payload_digest,
        stable_observation={"payload_digest": payload_digest},
    )
    evidence = EvidenceRef(
        ref=f"refs/vcscore/evidence/{operation_id}/1",
        evidence_digest=record.evidence_digest(),
        record_digest=record.record_digest(),
        payload_digest=record.payload_digest,
    )
    assert record.binding is not None
    transition = LogicalTransition(
        binding=record.binding,
        store_id=store.identity.store_id,
        resource_id=store.identity.resource_id,
        substrate_kind=store.identity.kind,
        driver="fixture",
        driver_version="1",
        base_heads=(),
        ingress_kind="command",
        semantic_op="image-fixture",
        payload_digest=payload_digest,
        evidence_digests=(evidence.evidence_digest,),
    )
    content_digest, entries = store.plan_revision_content(content, payload_digest=payload_digest, parents=())
    plan = PreparedRevisionPlan(
        binding=transition.binding,
        store_id=transition.store_id,
        transition_digest=transition.transition_digest(),
        base_heads=(),
        expected_parent_heads=(),
        content_digest=content_digest,
        materialization_class="noop",
        entries=entries,
    )
    preparation = RevisionPreparationRecord(
        operation_id=operation_id,
        binding=transition.binding,
        store_id=transition.store_id,
        resource_id=transition.resource_id,
        transition_digest=transition.transition_digest(),
        revision_plan_digest=plan.revision_plan_digest(),
        content_digest=content_digest,
        evidence_digests=transition.evidence_digests,
        evidence_refs=(evidence,),
    )
    head = store.create_revision_from_prepared(
        f"refs/tests/{operation_id}",
        transition=transition,
        plan=plan,
        preparation=preparation,
        payload_descriptor=ValidatedPayloadDescriptor.for_json_payload(payload),
        payload=payload,
        content=content,
        parents=(),
        evidence_resolver=lambda _ref: record,
    )
    store.validate_prepared_revision(head, evidence_resolver=lambda _ref: record)
    return tuple(
        StoredFileImage(
            image.manifest.ref,
            store.identity.store_id,
            store.identity.resource_id,
            head,
            f"data/images/{image.manifest.ref.digest[7:]}/manifest.json",
        )
        for image in images
    )
