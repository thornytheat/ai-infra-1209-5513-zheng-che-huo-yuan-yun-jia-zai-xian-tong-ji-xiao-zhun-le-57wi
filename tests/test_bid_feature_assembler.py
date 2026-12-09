"""Unit tests for bid_feature_assembler (TRAP-43, TRAP-53, TRAP-54)."""

from __future__ import annotations

import unittest

from freight_bid_feats.bid_feature_assembler import (
    AssemblerInputItem,
    BidFeatureAssemblerService,
)
from freight_bid_feats.cold_lane_fallback.contracts import FallbackResolution
from freight_bid_feats.haul_schema_registry.contracts import (
    FeatureSchemaEdition,
    SchemaWindow,
)
from freight_bid_feats.lane_feature_bridge.contracts import BridgedCorridorFeatures
from freight_bid_feats.trip_leakage_shield.contracts import LeakageCheckReport


def _edition(cfg_hash: str) -> FeatureSchemaEdition:
    return FeatureSchemaEdition(
        edition_id="ed_asm",
        revision_num=1,
        window=SchemaWindow("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
        corridor_bins=(0.0, 200.0, 800.0, 2000.0),
        tonnage_scale=30.0,
        toll_multiplier=1.0,
        ood_z_threshold=3.2,
        feature_names=("norm_distance_km", "ton_km_density", "axle_load_ratio", "toll_per_km"),
        config_hash=cfg_hash,
        updated_at_utc="2026-01-01T00:00:00Z",
    )


def _sample_item(sample_id: str, cfg_hash: str, dist: float | None = 0.4, toll: float | None = 1.2) -> AssemblerInputItem:
    all_none = dist is None and toll is None
    bridged = BridgedCorridorFeatures(
        sample_id=sample_id,
        lane_code="SH-SZ-01",
        province_pair="SH-GD",
        source_version="v1",
        target_edition_id="ed_asm",
        config_hash=cfg_hash,
        norm_distance_km=dist,
        ton_km_density=None if all_none else 0.55,
        axle_load_ratio=None if all_none else 1.1,
        toll_per_km=toll,
        corridor_bin_idx=-1 if all_none else 1,
        cache_hit=False,
    )
    leak = LeakageCheckReport(
        sample_id=sample_id,
        request_ts_utc="2026-06-15T08:00:00Z",
        retained_events=(),
        rejected_future_events=0,
        rejected_forbidden_fields=(),
        historical_mean_rate=None,
        leakage_blocked=False,
    )
    fb = FallbackResolution(
        sample_id=sample_id,
        resolved_scope="lane",
        resolved_key="SH-SZ-01",
        prior_rate_per_km=4.6,
        prior_toll_per_km=1.25,
        ood_distance=0.4,
        ood_rejected=False,
        raw_confidence=0.95,
        calibrated_confidence=0.72,
        fallback_reason="LANE_EXACT_MATCH",
        config_hash=cfg_hash,
    )
    return AssemblerInputItem(bridged=bridged, leakage=leak, fallback=fb)


class TestBidFeatureAssembler(unittest.TestCase):
    def setUp(self) -> None:
        self.assembler = BidFeatureAssemblerService()
        self.ed1 = _edition("asm_hash_1")
        self.ed2 = _edition("asm_hash_2")

    def test_empty_batch_returns_explicit_empty_status(self) -> None:
        """TRAP-43: empty batch returns EMPTY_BATCH cleanly with zero counts and no division by zero."""
        frame = self.assembler.assemble_frame("REQ-EMPTY", [], self.ed1)
        self.assertEqual(frame.status_code, "EMPTY_BATCH")
        self.assertEqual(frame.valid_sample_count, 0)
        self.assertEqual(frame.rows, ())

    def test_all_missing_batch_returns_all_missing_status(self) -> None:
        """TRAP-43: all-missing request features emit ALL_MISSING_FEATURES tri-state without crashing."""
        item = _sample_item("MISSING-1", "asm_hash_1", dist=None, toll=None)
        frame = self.assembler.assemble_frame("REQ-MISS", [item], self.ed1)
        self.assertEqual(frame.status_code, "ALL_MISSING_FEATURES")
        self.assertEqual(frame.all_missing_count, 1)
        self.assertEqual(frame.rows[0].validity_mask[:3], (0, 0, 0))

    def test_batch_one_vs_padded_batch_eight_invariance(self) -> None:
        """TRAP-53: batch=1 inference vector matches batch=8 padded vector for the same sample (<1e-6)."""
        item_single = _sample_item("INV-01", "asm_hash_1", dist=0.42, toll=1.31)
        frame_1 = self.assembler.assemble_frame("REQ-B1", [item_single], self.ed1, pad_to_batch=None)
        frame_8 = self.assembler.assemble_frame("REQ-B8", [item_single], self.ed1, pad_to_batch=8)
        self.assertEqual(len(frame_1.rows), 1)
        self.assertEqual(len(frame_8.rows), 8)
        self.assertEqual(frame_8.padded_slot_count, 7)
        for v1, v8 in zip(frame_1.rows[0].feature_vector, frame_8.rows[0].feature_vector):
            self.assertLess(abs(v1 - v8), 1e-6)
        self.assertEqual(frame_1.frame_digest, frame_8.frame_digest)

    def test_mixed_neighbors_do_not_alter_target_row(self) -> None:
        """TRAP-53: adding extreme neighbor samples to batch does not change target sample's vector."""
        target = _sample_item("TARGET", "asm_hash_1", dist=0.35, toll=1.10)
        extreme = _sample_item("EXTREME", "asm_hash_1", dist=9.99, toll=50.0)
        f_solo = self.assembler.assemble_frame("SOLO", [target], self.ed1)
        f_pair = self.assembler.assemble_frame("PAIR", [target, extreme], self.ed1)
        self.assertEqual(f_solo.rows[0].feature_vector, f_pair.rows[0].feature_vector)

    def test_config_hash_change_invalidates_packer_cache(self) -> None:
        """TRAP-54: changing edition config_hash clears packed row cache."""
        item1 = _sample_item("C1", "asm_hash_1")
        self.assembler.assemble_frame("R1", [item1], self.ed1)
        self.assembler.assemble_frame("R2", [item1], self.ed1)
        self.assertEqual(self.assembler.cache_stats()["cache_hits"], 1)

        item2 = _sample_item("C1", "asm_hash_2")
        self.assembler.assemble_frame("R3", [item2], self.ed2)
        self.assertEqual(self.assembler.cache_stats()["invalidation_count"], 2)
        self.assertEqual(self.assembler.cache_stats()["active_config_hash"], "asm_hash_2")

    def test_partial_missing_batch_classified_correctly(self) -> None:
        good = _sample_item("GOOD", "asm_hash_1", dist=0.5, toll=1.2)
        bad = _sample_item("BAD", "asm_hash_1", dist=None, toll=None)
        frame = self.assembler.assemble_frame("REQ-PART", [good, bad], self.ed1)
        self.assertEqual(frame.status_code, "PARTIAL_MISSING_FEATURES")
        self.assertEqual(frame.valid_sample_count, 2)
        self.assertEqual(frame.all_missing_count, 1)


if __name__ == "__main__":
    unittest.main()
