"""Durable incremental records used by conservative active-lease protection.

The single-segment delta engine serves the current lease index. Driver storage-profile
vocabulary remains shared; frontier experiments in ``_stubs`` are unimplemented.
"""

from vcs_core._incremental._contract import (
    AcceleratorStatus,
    CrashLagOrdering,
    DerivedViewContract,
    Health,
    ReadSafety,
    RebuildableAccelerator,
)
from vcs_core._incremental._delta_index import (
    TOMBSTONE,
    DeltaIndex,
    IndexSegment,
    SingleSegmentDeltaIndex,
)
from vcs_core._incremental._lease_index import ACTIVE_LEASE_INDEX_SCHEMA, ActiveLeaseIndex

__all__ = [
    "ACTIVE_LEASE_INDEX_SCHEMA",
    "TOMBSTONE",
    "AcceleratorStatus",
    "ActiveLeaseIndex",
    "CrashLagOrdering",
    "DeltaIndex",
    "DerivedViewContract",
    "Health",
    "IndexSegment",
    "ReadSafety",
    "RebuildableAccelerator",
    "SingleSegmentDeltaIndex",
]
