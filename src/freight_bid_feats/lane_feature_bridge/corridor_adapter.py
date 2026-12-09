"""Deterministic cross-version corridor adapter and config_hash-keyed cache."""

from __future__ import annotations

import math
from bisect import bisect_right

from freight_bid_feats.core.bounded_cache import BoundedLRUCache
from freight_bid_feats.core.freight_store import canonical_digest
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition
from freight_bid_feats.lane_feature_bridge.contracts import (
    BridgedCorridorFeatures,
    LegacyHaulSnapshot,
)


class CorridorFeatureAdapter:
    """Adapts v1/v2 freight snapshots to target schema edition with strict config_hash cache isolation."""

    def __init__(self, cache_max_entries: int | None = None) -> None:
        self._active_config_hash: str | None = None
        self._cache: BoundedLRUCache = BoundedLRUCache(max_entries=cache_max_entries, name="bridge")
        self.invalidation_count: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    def invalidate_for_hash(self, new_config_hash: str) -> bool:
        """Clear cached bridged vectors whenever upstream schema config_hash changes (TRAP-54)."""
        if self._active_config_hash != new_config_hash:
            self._cache.clear()
            self._active_config_hash = new_config_hash
            self.invalidation_count += 1
            return True
        return False

    def _compute_cache_key(self, snapshot: LegacyHaulSnapshot, edition: FeatureSchemaEdition) -> str:
        fingerprint = {
            "config_hash": edition.config_hash,
            "sample_id": snapshot.sample_id,
            "lane_code": snapshot.lane_code,
            "schema_version": snapshot.schema_version,
            "distance_km": snapshot.distance_km,
            "cargo_tons": snapshot.cargo_tons,
            "axle_count": snapshot.axle_count,
            "estimated_toll_yuan": snapshot.estimated_toll_yuan,
        }
        return canonical_digest(fingerprint)

    def _bin_distance(self, distance_km: float | None, bins: tuple[float, ...]) -> int:
        if distance_km is None or not math.isfinite(distance_km) or distance_km < 0:
            return -1
        idx = bisect_right(bins, distance_km) - 1
        return max(0, min(idx, len(bins) - 2))

    def compute_features(
        self, snapshot: LegacyHaulSnapshot, edition: FeatureSchemaEdition, cache_hit: bool = False
    ) -> BridgedCorridorFeatures:
        """Pure per-sample bridge math with no cache-key hashing or cache storage.

        The mixed-batch fast path calls this directly so that 10k unique quotes
        pay neither the per-item SHA-256 key cost nor retain cache entries.
        Output values are identical to :meth:`transform` on a cache miss.
        """
        notes: list[str] = []
        dist = snapshot.distance_km
        tons = snapshot.cargo_tons
        axles = snapshot.axle_count
        toll = snapshot.estimated_toll_yuan

        if snapshot.schema_version == "v1":
            notes.append("bridged_v1_to_v2")
        else:
            notes.append("native_v2_aligned")

        max_bin = max(edition.corridor_bins[-1], 1.0)
        norm_dist: float | None = None
        if dist is not None and math.isfinite(dist) and dist >= 0.0:
            norm_dist = round(dist / max_bin, 8)
        else:
            notes.append("missing_distance")

        ton_km_density: float | None = None
        if dist is not None and tons is not None and math.isfinite(dist) and math.isfinite(tons) and dist > 0.0 and tons >= 0.0:
            scaled_tons = tons / max(edition.tonnage_scale, 1e-6)
            ton_km_density = round(math.log1p(scaled_tons * dist) / math.log1p(max_bin), 8)
        else:
            notes.append("missing_ton_km")

        axle_load_ratio: float | None = None
        if tons is not None and axles is not None and axles > 0 and math.isfinite(tons) and tons >= 0.0:
            axle_load_ratio = round((tons / float(axles)) / max(edition.tonnage_scale / 4.0, 1e-6), 8)
        else:
            notes.append("missing_axle_ratio")

        toll_per_km: float | None = None
        if dist is not None and toll is not None and dist > 0.0 and math.isfinite(toll) and toll >= 0.0:
            toll_per_km = round((toll * edition.toll_multiplier) / dist, 8)
        else:
            notes.append("missing_toll_rate")

        bin_idx = self._bin_distance(dist, edition.corridor_bins)
        return BridgedCorridorFeatures(
            sample_id=snapshot.sample_id,
            lane_code=snapshot.lane_code,
            province_pair=snapshot.province_pair,
            source_version=snapshot.schema_version,
            target_edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            norm_distance_km=norm_dist,
            ton_km_density=ton_km_density,
            axle_load_ratio=axle_load_ratio,
            toll_per_km=toll_per_km,
            corridor_bin_idx=bin_idx,
            cache_hit=cache_hit,
            bridge_notes=tuple(notes),
        )

    def transform_direct(
        self, snapshot: LegacyHaulSnapshot, edition: FeatureSchemaEdition
    ) -> BridgedCorridorFeatures:
        """Cache-free transform used by the high-throughput mixed-batch runner."""
        return self.compute_features(snapshot, edition, cache_hit=False)

    def transform(self, snapshot: LegacyHaulSnapshot, edition: FeatureSchemaEdition) -> BridgedCorridorFeatures:
        # Enforce TRAP-54: cache is bound to edition.config_hash and auto-invalidated on change
        self.invalidate_for_hash(edition.config_hash)
        key = self._compute_cache_key(snapshot, edition)
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return BridgedCorridorFeatures(
                sample_id=cached.sample_id,
                lane_code=cached.lane_code,
                province_pair=cached.province_pair,
                source_version=cached.source_version,
                target_edition_id=cached.target_edition_id,
                config_hash=cached.config_hash,
                norm_distance_km=cached.norm_distance_km,
                ton_km_density=cached.ton_km_density,
                axle_load_ratio=cached.axle_load_ratio,
                toll_per_km=cached.toll_per_km,
                corridor_bin_idx=cached.corridor_bin_idx,
                cache_hit=True,
                bridge_notes=cached.bridge_notes,
            )

        self.cache_misses += 1
        result = self.compute_features(snapshot, edition, cache_hit=False)
        self._cache[key] = result
        return result
