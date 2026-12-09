"""Hierarchical cold-lane prior resolver with temperature-calibrated OOD rejection (TRAP-44, TRAP-54)."""

from __future__ import annotations

import json
import math
import threading
from typing import Sequence

from freight_bid_feats.cold_lane_fallback.contracts import (
    FallbackResolution,
    HierarchicalLanePrior,
)
from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


class HierarchyPriorResolver:
    """Resolves cold-lane priors (lane -> province_pair -> global) and flags OOD inputs."""

    def __init__(
        self,
        storage: FreightSqliteStorage,
        temperature: float = 2.4,
        min_lane_samples: int = 10,
    ) -> None:
        self._storage = storage
        self._temperature = max(0.1, float(temperature))
        self._min_lane_samples = max(1, int(min_lane_samples))
        self._cache_lock = threading.RLock()
        # ``_cached_hash`` / ``_prior_cache`` mirror the most recently resolved
        # hash for cache_stats() and the TRAP-54 invalidation hook.
        self._cached_hash: str | None = None
        self._prior_cache: dict[tuple[str, str], HierarchicalLanePrior] = {}
        # Per-config-hash prior stores. During a concurrent version switch,
        # quotes pinned to the old edition and quotes on the new edition are
        # processed by different threads simultaneously; a single shared cache
        # would let one hash's priors overwrite the other's and produce
        # batch/solo divergence in the cold-start decision.
        self._hash_caches: dict[str, dict[tuple[str, str], HierarchicalLanePrior]] = {}
        self.invalidation_count: int = 0

    def invalidate_for_hash(self, config_hash: str) -> bool:
        """Record a config_hash change (TRAP-54).

        The per-hash stores stay isolated; the legacy active view is dropped so
        cache_stats() reflects the newest hash. Prior rows for a hash are
        content-addressed by ``config_hash`` in SQLite and reloaded on demand.
        """
        with self._cache_lock:
            if self._cached_hash != config_hash:
                self._prior_cache = {}
                self._cached_hash = config_hash
                self.invalidation_count += 1
                return True
            return False

    def upsert_priors(self, priors: Sequence[HierarchicalLanePrior]) -> int:
        with self._storage.write_tx() as conn:
            for item in priors:
                conn.execute(
                    """
                    INSERT INTO lane_priors (scope_level, scope_key, config_hash, stats_json, sample_count)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(scope_level, scope_key, config_hash) DO UPDATE SET
                        stats_json = excluded.stats_json,
                        sample_count = excluded.sample_count
                    """,
                    (
                        item.scope_level,
                        item.scope_key,
                        item.config_hash,
                        json.dumps(item.to_dict(), sort_keys=True),
                        item.sample_count,
                    ),
                )
        # Seeded/updated priors may change any hash's contents; drop all stores.
        with self._cache_lock:
            self._hash_caches.clear()
            self._prior_cache = {}
        return len(priors)

    def _load_priors_for_hash(self, config_hash: str) -> dict[tuple[str, str], HierarchicalLanePrior]:
        self.invalidate_for_hash(config_hash)
        with self._cache_lock:
            cache = self._hash_caches.get(config_hash)
            if cache is None:
                cache = {}
                self._hash_caches[config_hash] = cache
            # Expose the requested hash's store as the active stats view.
            self._prior_cache = cache
        if cache:
            return cache
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                "SELECT scope_level, scope_key, stats_json FROM lane_priors WHERE config_hash = ?",
                (config_hash,),
            ).fetchall()
        loaded: dict[tuple[str, str], HierarchicalLanePrior] = {}
        for row in rows:
            prior = HierarchicalLanePrior.from_dict(json.loads(str(row["stats_json"])))
            loaded[(prior.scope_level, prior.scope_key)] = prior
        with self._cache_lock:
            cache.update(loaded)
        return cache

    def resolve(
        self,
        sample_id: str,
        lane_code: str,
        province_pair: str,
        observed_toll_per_km: float | None,
        historical_mean_rate: float | None,
        distance_km: float | None,
        edition: FeatureSchemaEdition,
    ) -> FallbackResolution:
        priors = self._load_priors_for_hash(edition.config_hash)
        fallback_reason = "LANE_EXACT_MATCH"
        selected = priors.get(("lane", lane_code))
        if selected is None or selected.sample_count < self._min_lane_samples:
            prov_prior = priors.get(("province_pair", province_pair))
            if prov_prior is not None and prov_prior.sample_count >= 3:
                selected = prov_prior
                fallback_reason = "COLD_LANE_TO_PROVINCE_PAIR"
            else:
                global_prior = priors.get(("global", "ALL"))
                if global_prior is None:
                    global_prior = HierarchicalLanePrior(
                        scope_level="global",
                        scope_key="ALL",
                        config_hash=edition.config_hash,
                        mean_rate_per_km=4.2 * edition.toll_multiplier,
                        std_rate_per_km=0.85,
                        mean_toll_per_km=1.15 * edition.toll_multiplier,
                        std_toll_per_km=0.35,
                        sample_count=100,
                    )
                selected = global_prior
                fallback_reason = "COLD_LANE_TO_GLOBAL"

        # Compute OOD Mahalanobis-like 1D/2D standardized distance
        sq_terms: list[float] = []
        if observed_toll_per_km is not None and math.isfinite(observed_toll_per_km):
            z_toll = (observed_toll_per_km - selected.mean_toll_per_km) / max(selected.std_toll_per_km, 0.05)
            sq_terms.append(z_toll * z_toll)
        if (
            historical_mean_rate is not None
            and distance_km is not None
            and distance_km > 0.0
            and math.isfinite(historical_mean_rate)
        ):
            rate_per_km = historical_mean_rate / distance_km
            z_rate = (rate_per_km - selected.mean_rate_per_km) / max(selected.std_rate_per_km, 0.1)
            sq_terms.append(z_rate * z_rate)

        ood_distance = round(math.sqrt(sum(sq_terms) / len(sq_terms)), 6) if sq_terms else 0.0
        # TRAP-44: explicit OOD rejection + temperature-scaled calibration
        raw_logit = 2.6 - 0.55 * ood_distance
        raw_conf = round(_sigmoid(raw_logit * 1.8), 6)
        calibrated_conf = round(_sigmoid(raw_logit / self._temperature), 6)
        ood_rejected = ood_distance > edition.ood_z_threshold
        if ood_rejected:
            fallback_reason = f"OOD_REJECTED_{fallback_reason}"
            calibrated_conf = round(min(calibrated_conf, 0.25), 6)

        return FallbackResolution(
            sample_id=sample_id,
            resolved_scope=selected.scope_level,
            resolved_key=selected.scope_key,
            prior_rate_per_km=selected.mean_rate_per_km,
            prior_toll_per_km=selected.mean_toll_per_km,
            ood_distance=ood_distance,
            ood_rejected=ood_rejected,
            raw_confidence=raw_conf,
            calibrated_confidence=calibrated_conf,
            fallback_reason=fallback_reason,
            config_hash=edition.config_hash,
        )

    def compute_ece(self, confidences: Sequence[float], outcomes: Sequence[int], n_bins: int = 5) -> float:
        """Compute Expected Calibration Error across probability bins."""
        if not confidences or len(confidences) != len(outcomes):
            return 0.0
        total = len(confidences)
        ece = 0.0
        for b in range(n_bins):
            lo, hi = b / n_bins, (b + 1) / n_bins
            indices = [
                i for i, p in enumerate(confidences)
                if (lo <= p < hi) or (b == n_bins - 1 and math.isclose(p, 1.0))
            ]
            if not indices:
                continue
            avg_conf = sum(confidences[i] for i in indices) / len(indices)
            avg_acc = sum(outcomes[i] for i in indices) / len(indices)
            ece += (len(indices) / total) * abs(avg_acc - avg_conf)
        return round(ece, 6)
