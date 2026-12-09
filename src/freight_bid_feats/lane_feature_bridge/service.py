"""Service facade for lane_feature_bridge."""

from __future__ import annotations

from typing import Sequence

from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition
from freight_bid_feats.lane_feature_bridge.contracts import (
    BridgedCorridorFeatures,
    LegacyHaulSnapshot,
)
from freight_bid_feats.lane_feature_bridge.corridor_adapter import CorridorFeatureAdapter


class LaneFeatureBridgeService:
    """Bridges legacy and current haulage snapshots under the active schema edition."""

    def __init__(self) -> None:
        self._adapter = CorridorFeatureAdapter()

    def on_schema_changed(self, edition: FeatureSchemaEdition) -> None:
        """Hook called by schema registry when config_hash changes."""
        self._adapter.invalidate_for_hash(edition.config_hash)

    def bridge_one(self, snapshot: LegacyHaulSnapshot, edition: FeatureSchemaEdition) -> BridgedCorridorFeatures:
        return self._adapter.transform(snapshot, edition)

    def bridge_direct(self, snapshot: LegacyHaulSnapshot, edition: FeatureSchemaEdition) -> BridgedCorridorFeatures:
        """Cache-free per-sample bridge for the batch-invariant fast path."""
        return self._adapter.transform_direct(snapshot, edition)

    def bridge_batch(
        self,
        snapshots: Sequence[LegacyHaulSnapshot],
        edition: FeatureSchemaEdition,
    ) -> list[BridgedCorridorFeatures]:
        return [self._adapter.transform(snap, edition) for snap in snapshots]

    def cache_stats(self) -> dict[str, int | str | None]:
        return {
            "active_config_hash": self._adapter._active_config_hash,
            "cache_entries": len(self._adapter._cache),
            "cache_hits": self._adapter.cache_hits,
            "cache_misses": self._adapter.cache_misses,
            "invalidation_count": self._adapter.invalidation_count,
            "cache_evictions": self._adapter._cache.evictions,
            "cache_max_entries": self._adapter._cache.max_entries,
        }
