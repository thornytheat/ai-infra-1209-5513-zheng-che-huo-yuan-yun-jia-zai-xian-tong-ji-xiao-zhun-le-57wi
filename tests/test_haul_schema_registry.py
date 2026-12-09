"""Unit tests for haul_schema_registry (TRAP-25, TRAP-26)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freight_bid_feats.core.freight_store import FreightDomainError, FreightSqliteStorage
from freight_bid_feats.haul_schema_registry import (
    HaulSchemaRegistryService,
    SchemaPublishRequest,
    SchemaWindow,
)


class TestHaulSchemaRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "registry.sqlite3"
        self.snap_path = Path(self.tmp.name) / "snapshot.json"
        self.storage = FreightSqliteStorage(self.db_path)
        self.service = HaulSchemaRegistryService(self.storage, snapshot_path=self.snap_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_req(self, edition_id: str = "ed_v1", expected_rev: int = 0) -> SchemaPublishRequest:
        return SchemaPublishRequest(
            edition_id=edition_id,
            expected_revision=expected_rev,
            valid_from_utc="2026-01-01T00:00:00Z",
            valid_until_utc="2026-07-01T00:00:00Z",
            corridor_bins=(0.0, 200.0, 600.0, 1500.0),
            tonnage_scale=30.0,
            toll_multiplier=1.0,
        )

    def test_half_open_window_boundary_adjacent_editions(self) -> None:
        """TRAP-25: adjacent half-open UTC intervals [a, b) and [b, c) must not overlap."""
        self.service.publish_edition(self._base_req("ed_h1", 0))
        req_h2 = SchemaPublishRequest(
            edition_id="ed_h2",
            expected_revision=1,
            valid_from_utc="2026-07-01T00:00:00Z",
            valid_until_utc="2027-01-01T00:00:00Z",
            corridor_bins=(0.0, 250.0, 700.0, 1800.0),
            tonnage_scale=32.0,
            toll_multiplier=1.1,
        )
        res = self.service.publish_edition(req_h2)
        self.assertEqual(res["overlap_conflicts"], [])
        self.assertEqual(self.service.edition_at("2026-06-30T23:59:59Z").edition_id, "ed_h1")
        self.assertEqual(self.service.edition_at("2026-07-01T00:00:00Z").edition_id, "ed_h2")

    def test_overlapping_window_rejected_and_flagged(self) -> None:
        """TRAP-25: overlapping UTC effective windows raise SCHEMA_WINDOW_OVERLAP unless overridden."""
        self.service.publish_edition(self._base_req("ed_h1", 0))
        overlap_req = SchemaPublishRequest(
            edition_id="ed_overlap",
            expected_revision=1,
            valid_from_utc="2026-05-01T00:00:00+08:00",
            valid_until_utc="2026-09-01T00:00:00Z",
            corridor_bins=(0.0, 200.0, 600.0, 1500.0),
            tonnage_scale=30.0,
            toll_multiplier=1.0,
        )
        with self.assertRaises(FreightDomainError) as ctx:
            self.service.publish_edition(overlap_req)
        self.assertEqual(ctx.exception.code, "SCHEMA_WINDOW_OVERLAP")
        self.assertIn("ed_h1", ctx.exception.detail["conflicting_editions"])

    def test_optimistic_lock_rejects_stale_revision(self) -> None:
        """TRAP-26: stale expected_revision is rejected with STALE_REVISION_CONFLICT."""
        self.service.publish_edition(self._base_req("ed_h1", 0))
        stale_req = SchemaPublishRequest(
            edition_id="ed_stale",
            expected_revision=0,
            valid_from_utc="2026-07-01T00:00:00Z",
            valid_until_utc="2027-01-01T00:00:00Z",
            corridor_bins=(0.0, 200.0, 600.0, 1500.0),
            tonnage_scale=30.0,
            toll_multiplier=1.0,
        )
        with self.assertRaises(FreightDomainError) as ctx:
            self.service.publish_edition(stale_req)
        self.assertEqual(ctx.exception.code, "STALE_REVISION_CONFLICT")
        self.assertEqual(self.service.current_cursor().revision_num, 1)  # type: ignore[union-attr]

    def test_timezone_offset_normalized_to_utc(self) -> None:
        win = SchemaWindow("2026-03-01T08:00:00+08:00", "2026-03-02T08:00:00+08:00")
        self.assertTrue(win.contains("2026-03-01T00:00:00Z"))
        self.assertFalse(win.contains("2026-03-02T00:00:00Z"))

    def test_rollback_updates_cursor_and_notifies_hooks(self) -> None:
        seen_hashes: list[str] = []
        self.service.register_invalidation_hook(lambda ed: seen_hashes.append(ed.config_hash))
        res1 = self.service.publish_edition(self._base_req("ed_1", 0))
        res2 = self.service.publish_edition(
            SchemaPublishRequest(
                edition_id="ed_2",
                expected_revision=1,
                valid_from_utc="2026-07-01T00:00:00Z",
                valid_until_utc="2027-01-01T00:00:00Z",
                corridor_bins=(0.0, 300.0, 900.0),
                tonnage_scale=35.0,
                toll_multiplier=1.2,
            )
        )
        rolled = self.service.rollback_to_edition("ed_1", expected_revision=2)
        self.assertEqual(rolled.edition_id, "ed_1")
        self.assertEqual(rolled.config_hash, res1["config_hash"])
        self.assertEqual(len(seen_hashes), 3)
        self.assertNotEqual(res1["config_hash"], res2["config_hash"])

    def test_atomic_snapshot_written_and_wal_enabled(self) -> None:
        self.service.publish_edition(self._base_req("ed_wal", 0))
        self.assertTrue(self.snap_path.is_file())
        self.assertEqual(self.storage.wal_mode_status(), "wal")


if __name__ == "__main__":
    unittest.main()
