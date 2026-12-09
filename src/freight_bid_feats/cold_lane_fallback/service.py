"""Service facade for cold_lane_fallback."""

from __future__ import annotations

from typing import Sequence

from freight_bid_feats.cold_lane_fallback.contracts import (
    FallbackResolution,
    HierarchicalLanePrior,
)
from freight_bid_feats.cold_lane_fallback.hierarchy_prior import HierarchyPriorResolver
from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition


class ColdLaneFallbackService:
    """Provides hierarchical cold-lane prior lookup and OOD rejection."""

    def __init__(
        self,
        storage: FreightSqliteStorage,
        temperature: float = 2.4,
        min_lane_samples: int = 10,
    ) -> None:
        self._resolver = HierarchyPriorResolver(
            storage=storage,
            temperature=temperature,
            min_lane_samples=min_lane_samples,
        )

    def on_schema_changed(self, edition: FeatureSchemaEdition) -> None:
        self._resolver.invalidate_for_hash(edition.config_hash)

    def seed_priors(self, priors: Sequence[HierarchicalLanePrior]) -> int:
        return self._resolver.upsert_priors(priors)

    def resolve_fallback(
        self,
        sample_id: str,
        lane_code: str,
        province_pair: str,
        observed_toll_per_km: float | None,
        historical_mean_rate: float | None,
        distance_km: float | None,
        edition: FeatureSchemaEdition,
    ) -> FallbackResolution:
        return self._resolver.resolve(
            sample_id=sample_id,
            lane_code=lane_code,
            province_pair=province_pair,
            observed_toll_per_km=observed_toll_per_km,
            historical_mean_rate=historical_mean_rate,
            distance_km=distance_km,
            edition=edition,
        )

    def measure_ece(self, confidences: Sequence[float], outcomes: Sequence[int], n_bins: int = 5) -> float:
        return self._resolver.compute_ece(confidences, outcomes, n_bins=n_bins)

    def cache_stats(self) -> dict[str, int | str | None]:
        return {
            "cached_config_hash": self._resolver._cached_hash,
            "prior_entries": len(self._resolver._prior_cache),
            "invalidation_count": self._resolver.invalidation_count,
        }
