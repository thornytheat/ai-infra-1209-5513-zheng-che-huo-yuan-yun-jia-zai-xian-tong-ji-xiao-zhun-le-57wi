"""Contracts for assembled freight bid feature frames and batch-invariant sample rows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from freight_bid_feats.cold_lane_fallback.contracts import FallbackResolution
from freight_bid_feats.lane_feature_bridge.contracts import BridgedCorridorFeatures
from freight_bid_feats.trip_leakage_shield.contracts import LeakageCheckReport


@dataclass(frozen=True)
class AssemblerInputItem:
    """Normalized per-sample inputs fed into frame packing."""

    bridged: BridgedCorridorFeatures
    leakage: LeakageCheckReport
    fallback: FallbackResolution
    is_padding: bool = False


@dataclass(frozen=True)
class AssembledSampleRow:
    """Single bid request feature row with strict validity mask and zero-padded slots."""

    sample_id: str
    feature_vector: tuple[float, ...]
    validity_mask: tuple[int, ...]
    is_padding: bool
    all_missing: bool
    ood_rejected: bool
    resolved_scope: str
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "feature_vector": list(self.feature_vector),
            "validity_mask": list(self.validity_mask),
            "is_padding": self.is_padding,
            "all_missing": self.all_missing,
            "ood_rejected": self.ood_rejected,
            "resolved_scope": self.resolved_scope,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class AssembledBidFrame:
    """Batch feature frame carrying status tri-state, invariant vectors, and frame digest."""

    request_id: str
    edition_id: str
    config_hash: str
    status_code: str  # "VALID_FRAME" | "EMPTY_BATCH" | "ALL_MISSING_FEATURES" | "PARTIAL_MISSING_FEATURES"
    valid_sample_count: int
    padded_slot_count: int
    all_missing_count: int
    fallback_count: int
    leakage_rejected_count: int
    rows: tuple[AssembledSampleRow, ...]
    frame_digest: str
    cache_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "status_code": self.status_code,
            "valid_sample_count": self.valid_sample_count,
            "padded_slot_count": self.padded_slot_count,
            "all_missing_count": self.all_missing_count,
            "fallback_count": self.fallback_count,
            "leakage_rejected_count": self.leakage_rejected_count,
            "rows": [r.to_dict() for r in self.rows],
            "frame_digest": self.frame_digest,
            "cache_hit": self.cache_hit,
        }
