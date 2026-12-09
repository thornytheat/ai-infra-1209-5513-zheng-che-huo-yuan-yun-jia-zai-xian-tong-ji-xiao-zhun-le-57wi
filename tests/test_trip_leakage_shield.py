"""Unit tests for trip_leakage_shield (TRAP-42)."""

from __future__ import annotations

import unittest

from freight_bid_feats.core.freight_store import FreightDomainError
from freight_bid_feats.trip_leakage_shield import TripLeakageShieldService


class TestTripLeakageShield(unittest.TestCase):
    def setUp(self) -> None:
        self.shield = TripLeakageShieldService(strict_reject_mode=False)

    def test_rejects_future_and_simultaneous_trip_events(self) -> None:
        """TRAP-42: events with timestamp >= request_ts_utc are excluded from historical mean."""
        report = self.shield.guard_sample(
            sample_id="REQ-100",
            request_ts_utc="2026-06-15T10:00:00Z",
            metadata={},
            historical_events=[
                {"event_id": "PAST-1", "lane_code": "L1", "event_ts_utc": "2026-06-14T10:00:00Z", "settled_rate_yuan": 4000.0},
                {"event_id": "SAME-TS", "lane_code": "L1", "event_ts_utc": "2026-06-15T10:00:00Z", "settled_rate_yuan": 9000.0},
                {"event_id": "FUTURE-1", "lane_code": "L1", "event_ts_utc": "2026-06-16T10:00:00Z", "settled_rate_yuan": 12000.0},
            ],
        )
        self.assertEqual(len(report.retained_events), 1)
        self.assertEqual(report.rejected_future_events, 2)
        self.assertAlmostEqual(report.historical_mean_rate, 4000.0)  # type: ignore[arg-type]
        self.assertTrue(report.leakage_blocked)

    def test_modifying_future_events_does_not_alter_past_features(self) -> None:
        """TRAP-42: changing future trip settled_rate_yuan must not alter earlier sample's historical rate."""
        records_a = [
            ("S1", "L1", "2026-06-01T08:00:00Z", 3000.0),
            ("S2", "L1", "2026-06-02T08:00:00Z", 3600.0),
            ("S3_TEST", "L1", "2026-06-05T08:00:00Z", 5000.0),
        ]
        records_b = [
            ("S1", "L1", "2026-06-01T08:00:00Z", 3000.0),
            ("S2", "L1", "2026-06-02T08:00:00Z", 3600.0),
            ("S3_TEST", "L1", "2026-06-05T08:00:00Z", 99999.0),
        ]
        oof_a = self.shield.compute_causal_oof_means(records_a)
        oof_b = self.shield.compute_causal_oof_means(records_b)
        self.assertIsNone(oof_a["S1"])
        self.assertEqual(oof_a["S2"], oof_b["S2"])
        self.assertAlmostEqual(oof_a["S2"], 3000.0)  # type: ignore[arg-type]
        self.assertAlmostEqual(oof_a["S3_TEST"], 3300.0)  # type: ignore[arg-type]

    def test_detects_post_dispatch_forbidden_metadata(self) -> None:
        report = self.shield.guard_sample(
            sample_id="REQ-101",
            request_ts_utc="2026-06-15T10:00:00Z",
            metadata={"actual_unload_ts": "2026-06-17T00:00:00Z", "final_settlement_yuan": 5100.0},
            historical_events=[],
        )
        self.assertTrue(report.leakage_blocked)
        self.assertEqual(report.rejected_forbidden_fields, ("actual_unload_ts", "final_settlement_yuan"))

    def test_strict_mode_raises_on_post_dispatch_fields(self) -> None:
        strict_shield = TripLeakageShieldService(strict_reject_mode=True)
        with self.assertRaises(FreightDomainError) as ctx:
            strict_shield.guard_sample(
                sample_id="REQ-102",
                request_ts_utc="2026-06-15T10:00:00Z",
                metadata={"delay_penalty_yuan": 200.0},
                historical_events=[],
            )
        self.assertEqual(ctx.exception.code, "POST_DISPATCH_LEAKAGE")

    def test_timezone_aware_comparison_across_offsets(self) -> None:
        # 2026-06-15T17:00:00+08:00 == 2026-06-15T09:00:00Z (strictly before 10:00Z)
        # 2026-06-15T19:00:00+08:00 == 2026-06-15T11:00:00Z (future vs 10:00Z)
        report = self.shield.guard_sample(
            sample_id="REQ-TZ",
            request_ts_utc="2026-06-15T10:00:00Z",
            metadata={},
            historical_events=[
                {"event_id": "TZ-PAST", "lane_code": "L1", "event_ts_utc": "2026-06-15T17:00:00+08:00", "settled_rate_yuan": 4200.0},
                {"event_id": "TZ-FUT", "lane_code": "L1", "event_ts_utc": "2026-06-15T19:00:00+08:00", "settled_rate_yuan": 8000.0},
            ],
        )
        self.assertEqual(len(report.retained_events), 1)
        self.assertEqual(report.retained_events[0].event_id, "TZ-PAST")

    def test_excludes_self_event_id_even_if_timestamp_malformed_or_earlier(self) -> None:
        report = self.shield.guard_sample(
            sample_id="SELF-ID",
            request_ts_utc="2026-06-15T10:00:00Z",
            metadata={},
            historical_events=[
                {"event_id": "SELF-ID", "lane_code": "L1", "event_ts_utc": "2026-06-14T00:00:00Z", "settled_rate_yuan": 5000.0},
            ],
        )
        self.assertEqual(len(report.retained_events), 0)
        self.assertEqual(report.rejected_future_events, 1)


if __name__ == "__main__":
    unittest.main()
