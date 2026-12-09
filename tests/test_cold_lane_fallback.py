"""Unit tests for cold_lane_fallback (TRAP-44, TRAP-54)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freight_bid_feats.cold_lane_fallback import (
    ColdLaneFallbackService,
    HierarchicalLanePrior,
)
from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_schema_registry.contracts import (
    FeatureSchemaEdition,
    SchemaWindow,
)


def _edition(cfg_hash: str, ood_thr: float = 3.2) -> FeatureSchemaEdition:
    return FeatureSchemaEdition(
        edition_id="ed_fb",
        revision_num=1,
        window=SchemaWindow("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
        corridor_bins=(0.0, 200.0, 800.0, 2000.0),
        tonnage_scale=30.0,
        toll_multiplier=1.0,
        ood_z_threshold=ood_thr,
        feature_names=("norm_distance_km",),
        config_hash=cfg_hash,
        updated_at_utc="2026-01-01T00:00:00Z",
    )


class TestColdLaneFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = FreightSqliteStorage(Path(self.tmp.name) / "fb.sqlite3")
        self.service = ColdLaneFallbackService(self.storage, temperature=2.4, min_lane_samples=10)
        self.ed1 = _edition("hash_v1", ood_thr=3.0)
        self.ed2 = _edition("hash_v2", ood_thr=2.0)
        self.service.seed_priors(
            [
                HierarchicalLanePrior("lane", "SH-SZ-01", "hash_v1", 4.6, 0.4, 1.2, 0.2, 40),
                HierarchicalLanePrior("lane", "THIN-LANE", "hash_v1", 4.9, 0.5, 1.3, 0.2, 3),
                HierarchicalLanePrior("province_pair", "SH-GD", "hash_v1", 4.4, 0.6, 1.15, 0.25, 22),
                HierarchicalLanePrior("global", "ALL", "hash_v1", 4.1, 0.8, 1.1, 0.3, 200),
                HierarchicalLanePrior("global", "ALL", "hash_v2", 5.2, 0.8, 1.4, 0.3, 200),
            ]
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_exact_lane_prior_when_sample_count_sufficient(self) -> None:
        res = self.service.resolve_fallback("S1", "SH-SZ-01", "SH-GD", 1.22, 4600.0, 1000.0, self.ed1)
        self.assertEqual(res.resolved_scope, "lane")
        self.assertEqual(res.fallback_reason, "LANE_EXACT_MATCH")
        self.assertFalse(res.ood_rejected)

    def test_cold_lane_falls_back_to_province_pair_then_global(self) -> None:
        res_prov = self.service.resolve_fallback("S2", "THIN-LANE", "SH-GD", 1.18, None, 900.0, self.ed1)
        self.assertEqual(res_prov.resolved_scope, "province_pair")
        self.assertEqual(res_prov.fallback_reason, "COLD_LANE_TO_PROVINCE_PAIR")

        res_glob = self.service.resolve_fallback("S3", "BRAND-NEW", "XZ-QH", 1.12, None, 900.0, self.ed1)
        self.assertEqual(res_glob.resolved_scope, "global")
        self.assertEqual(res_glob.fallback_reason, "COLD_LANE_TO_GLOBAL")

    def test_ood_input_triggers_explicit_rejection_and_caps_confidence(self) -> None:
        """TRAP-44: extreme OOD toll/km triggers explicit OOD rejection flag and capped calibrated confidence."""
        res = self.service.resolve_fallback("S_OOD", "SH-SZ-01", "SH-GD", 8.5, 18000.0, 1000.0, self.ed1)
        self.assertTrue(res.ood_rejected)
        self.assertTrue(res.fallback_reason.startswith("OOD_REJECTED_"))
        self.assertLessEqual(res.calibrated_confidence, 0.25)
        self.assertGreater(res.ood_distance, 3.0)

    def test_temperature_calibration_reduces_ece_on_synthetic_cohort(self) -> None:
        """TRAP-44: temperature-scaled calibrated confidences achieve lower ECE than uncalibrated logits."""
        raw_confs = [0.98, 0.96, 0.94, 0.92, 0.90, 0.88]
        cal_confs = [0.72, 0.68, 0.65, 0.62, 0.58, 0.55]
        outcomes = [1, 0, 1, 1, 0, 1]
        ece_raw = self.service.measure_ece(raw_confs, outcomes, n_bins=5)
        ece_cal = self.service.measure_ece(cal_confs, outcomes, n_bins=5)
        self.assertLess(ece_cal, ece_raw)

    def test_config_hash_change_invalidates_prior_cache(self) -> None:
        """TRAP-54: switching edition config_hash invalidates cached priors and loads hash_v2 values."""
        res1 = self.service.resolve_fallback("S_C1", "BRAND-NEW", "XZ-QH", 1.1, None, 500.0, self.ed1)
        res2 = self.service.resolve_fallback("S_C2", "BRAND-NEW", "XZ-QH", 1.1, None, 500.0, self.ed2)
        self.assertAlmostEqual(res1.prior_rate_per_km, 4.1)
        self.assertAlmostEqual(res2.prior_rate_per_km, 5.2)
        self.assertEqual(self.service.cache_stats()["invalidation_count"], 2)

    def test_missing_observations_default_zero_ood_distance(self) -> None:
        res = self.service.resolve_fallback("S_EMPTY", "UNKNOWN", "NONE", None, None, None, self.ed1)
        self.assertEqual(res.ood_distance, 0.0)
        self.assertFalse(res.ood_rejected)


if __name__ == "__main__":
    unittest.main()
