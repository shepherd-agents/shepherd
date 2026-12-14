"""vcs-core test-support seam — supported for tests, NOT the product API.

Cross-module test code needs a handful of vcs-core internals as fixtures,
builders, and records (a session-info record, the world-storage manager and its
store spec, a hook manager, the operation-journal ref helper, the world-operation
builders). Before this seam, ~113 test-import instances reached directly into
`vcs_core._*` private modules, so any internal move broke the suite at collection
time. This module centralises that reach into one sanctioned, guarded place: the
private imports live here, and tests import from `vcs_core.testing`.

Discipline (guarded by test_vcs_core_testing_boundary.py):
- this module imports no `shepherd`/`shepherd2` code;
- no production `vcs_core` module imports from `vcs_core.testing` (one-way).

Not here (deliberate): `SessionDaemon`. Its one cross-module use is a
`monkeypatch.setattr` on the real `_session` module attribute, which a re-export
cannot serve (patching must target the module the daemon is read from). A daemon
harness/fake seam is deferred until a genuine consumer exists (260704-1410-plan
D-B). This is the general test seam; the SPI conformance kit is `vcs_core.spi.testing`.
"""

from __future__ import annotations

from vcs_core import _shared_runtime_cache as shared_runtime_cache_module
from vcs_core import _workspace_materialization as workspace_materialization_module
from vcs_core._authority import read_pending_authority_settlement, write_pending_authority_settlement
from vcs_core._dirty_flag import clear_dirty_flag, write_dirty_flag
from vcs_core._hooks import HookManager
from vcs_core._host_cache import HOST_CACHE_HOME_ENV
from vcs_core._ipc import SessionInfo
from vcs_core._materialization_run import MaterializationRun, read_materialization_run, write_materialization_run
from vcs_core._patch_manager import PatchManager
from vcs_core._permission_plan_evidence import permission_plan_digest
from vcs_core._retained_output_settlement import read_retained_output_settlement, retained_output_settlement_ref
from vcs_core._substrate_store import SUBSTRATE_REVISION_METADATA_PATH
from vcs_core._substrate_tree_read import read_substrate_workspace_file
from vcs_core._workspace_adoption import adopt_workspace_baseline
from vcs_core._workspace_authority import _pending_path as pending_workspace_authority_path
from vcs_core._workspace_authority import pending_workspace_authority_records
from vcs_core._workspace_materialization import WORKSPACE_CHECKPOINT_REF, read_checkpoint
from vcs_core._world_installation import SubstrateStoreSpec
from vcs_core._world_operation_builder import CandidateSelection, OperationFinalBuilder
from vcs_core._world_refs import operation_journal_ref, world_pin_ref
from vcs_core._world_storage_installation import DEFAULT_WORKSPACE_STORE_ID, open_or_init_default_world_storage
from vcs_core._world_storage_manager import (
    WorldStorageManager,
)
from vcs_core._world_storage_records import DEFAULT_GROUND_REF
from vcs_core._world_substrate_adapters import WorkspaceSubstrateAdapter, workspace_state_revision_payload
from vcs_core._world_types import canonical_bytes, canonical_digest, compact_json_bytes
from vcs_core.testing._preparation_fixture import (
    build_preparation_fixture,
    local_preparation_available,
    local_preparation_profile,
)
from vcs_core.testing._shared_runtime_fixture import restore_owner_write
from vcs_core.testing._stored_image_fixture import (
    capture_preparation_fixture,
    store_file_image_fixture,
    stored_preparation_fixture,
)


def host_io_guard_depth() -> int:
    """The calling thread's advisory-bypass depth; zero means interception is active.

    Tests use it to pin that a run's task body is entered with interception active, while
    the mechanism's own scopes (``PatchManager.guard``) and the leaf bypass
    (``trusted_host_file_io``) raise it.
    """
    return int(getattr(PatchManager._tls, "depth", 0))


__all__ = [
    "DEFAULT_GROUND_REF",
    "DEFAULT_WORKSPACE_STORE_ID",
    "HOST_CACHE_HOME_ENV",
    "SUBSTRATE_REVISION_METADATA_PATH",
    "WORKSPACE_CHECKPOINT_REF",
    "CandidateSelection",
    "HookManager",
    "MaterializationRun",
    "OperationFinalBuilder",
    "SessionInfo",
    "SubstrateStoreSpec",
    "WorkspaceSubstrateAdapter",
    "WorldStorageManager",
    "adopt_workspace_baseline",
    "build_preparation_fixture",
    "canonical_bytes",
    "canonical_digest",
    "capture_preparation_fixture",
    "clear_dirty_flag",
    "compact_json_bytes",
    "host_io_guard_depth",
    "local_preparation_available",
    "local_preparation_profile",
    "open_or_init_default_world_storage",
    "operation_journal_ref",
    "pending_workspace_authority_path",
    "pending_workspace_authority_records",
    "permission_plan_digest",
    "read_checkpoint",
    "read_materialization_run",
    "read_pending_authority_settlement",
    "read_retained_output_settlement",
    "read_world_workspace_file",
    "restore_owner_write",
    "retained_output_settlement_ref",
    "shared_runtime_cache_module",
    "store_file_image_fixture",
    "stored_preparation_fixture",
    "workspace_materialization_module",
    "workspace_state_revision_payload",
    "world_pin_ref",
    "write_dirty_flag",
    "write_materialization_run",
    "write_pending_authority_settlement",
]


def read_world_workspace_file(
    manager: WorldStorageManager, world_oid: str, path: str, *, binding: str = "workspace"
) -> bytes | None:
    """Read one file's bytes from a published world's ``binding`` head (tests only).

    Settlement verbs publish worlds without materializing the working directory, so tests that
    assert on post-settlement content read from the world head rather than disk. Returns the file
    bytes, or ``None`` when the binding/head/path does not resolve. Centralizes the
    ``read_world`` → head → store → ``read_substrate_workspace_file`` chain that settlement tests
    across packages would otherwise each reach into ``vcs_core._*`` to perform.
    """
    world = manager.read_world(world_oid)
    head = world.snapshot.head_for(binding)
    substrate = manager.store(head.store_id)
    result = read_substrate_workspace_file(substrate.repo, head.head, path)
    return None if result is None else result[0]
