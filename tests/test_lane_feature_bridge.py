"""Unit tests for lane_feature_bridge (TRAP-54)."""

from __future__ import annotations

import unittest

from freight_bid_feats.haul_schema_registry.contracts import (
    FeatureSchemaEdition,
    SchemaWindow,
)
from freight_bid_feats.lane_feature_bridge import (
    LaneFeatureBridgeService,
    LegacyHaulSnapshot,
)


def _make_edition(edition_id: str, bins: tuple[float, ...], toll_mult: float, cfg_hash: str) -> FeatureSchemaEdition:
    return FeatureSchemaEdition(
        edition_id=edition_id,
        revision_num=1,
        window=SchemaWindow("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
        corridor_bins=bins,
        tonnage_scale=30.0,
        toll_multiplier=toll_mult,
        ood_z_threshold=3.2,
        feature_names=("norm_distance_km", "ton_km_density", "axle_load_ratio", "toll_per_km"),
        config_hash=cfg_hash,
        updated_at_utc="2026-01-01T00:00:00Z",
    )


class TestLaneFeatureBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.service = LaneFeatureBridgeService()
        self.ed_a = _make_edition("ed_a", (0.0, 200.0, 600.0, 2000.0), 1.0, "hash_a")
        self.ed_b = _make_edition("ed_b", (0.0, 500.0, 1000.0, 2000.0), 1.5, "hash_b")

    def test_v1_to_v2_corridor_bridging_values(self) -> None:
        snap = LegacyHaulSnapshot(
            sample_id="S1",
            lane_code="L1",
            province_pair="SH-GD",
            request_ts_utc="2026-06-01T00:00:00Z",
            schema_version="v1",
            distance_km=500.0,
            cargo_tons=30.0,
            axle_count=6,
            estimated_toll_yuan=600.0,
        )
        out = self.service.bridge_one(snap, self.ed_a)
        self.assertAlmostEqual(out.norm_distance_km, 0.25)  # type: ignore[arg-type]
        self.assertAlmostEqual(out.toll_per_km, 1.2)  # type: ignore[arg-type]
        self.assertEqual(out.corridor_bin_idx, 1)
        self.assertIn("bridged_v1_to_v2", out.bridge_notes)

    def test_cache_hit_on_identical_config_hash(self) -> None:
        snap = LegacyHaulSnapshot(
            sample_id="S2",
            lane_code="L1",
            province_pair="SH-GD",
            request_ts_utc="2026-06-01T00:00:00Z",
            distance_km=400.0,
            cargo_tons=20.0,
            axle_count=4,
            estimated_toll_yuan=400.0,
        )
        first = self.service.bridge_one(snap, self.ed_a)
        second = self.service.bridge_one(snap, self.ed_a)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

    def test_config_hash_change_invalidates_bridge_cache(self) -> None:
        """TRAP-54: changing edition config_hash invalidates cached features and recomputes toll/bin."""
        snap = LegacyHaulSnapshot(
            sample_id="S3",
            lane_code="L1",
            province_pair="SH-GD",
            request_ts_utc="2026-06-01T00:00:00Z",
            distance_km=300.0,
            cargo_tons=24.0,
            axle_count=6,
            estimated_toll_yuan=300.0,
        )
        out_a = self.service.bridge_one(snap, self.ed_a)
        out_b = self.service.bridge_one(snap, self.ed_b)
        self.assertFalse(out_b.cache_hit)
        self.assertEqual(out_a.corridor_bin_idx, 1)
        self.assertEqual(out_b.corridor_bin_idx, 0)
        self.assertAlmostEqual(out_b.toll_per_km, 1.5)  # type: ignore[arg-type]
        self.assertEqual(self.service.cache_stats()["invalidation_count"], 2)

    def test_missing_fields_handled_without_crash(self) -> None:
        snap = LegacyHaulSnapshot.from_dict(
            {
                "sample_id": "S4",
                "request_ts_utc": "2026-06-01T00:00:00Z",
                "distance_km": "N/A",
                "cargo_tons": "",
                "axle_count": None,
            }
        )
        out = self.service.bridge_one(snap, self.ed_a)
        self.assertIsNone(out.norm_distance_km)
        self.assertIsNone(out.toll_per_km)
        self.assertEqual(out.corridor_bin_idx, -1)

    def test_zero_distance_and_zero_axles_safe(self) -> None:
        snap = LegacyHaulSnapshot(
            sample_id="S5",
            lane_code="L1",
            province_pair="SH-GD",
            request_ts_utc="2026-06-01T00:00:00Z",
            distance_km=0.0,
            cargo_tons=10.0,
            axle_count=0,
            estimated_toll_yuan=100.0,
        )
        out = self.service.bridge_one(snap, self.ed_a)
        self.assertIsNone(out.toll_per_km)
        self.assertIsNone(out.axle_load_ratio)

    def test_batch_bridging_preserves_order(self) -> None:
        snaps = [
            LegacyHaulSnapshot("B1", "L1", "SH-GD", "2026-06-01T00:00:00Z", distance_km=100.0),
            LegacyHaulSnapshot("B2", "L2", "BJ-TJ", "2026-06-01T00:00:00Z", distance_km=800.0),
        ]
        res = self.service.bridge_batch(snaps, self.ed_a)
        self.assertEqual([r.sample_id for r in res], ["B1", "B2"])
        self.assertEqual([r.corridor_bin_idx for r in res], [0, 2])


if __name__ == "__main__":
    unittest.main()
