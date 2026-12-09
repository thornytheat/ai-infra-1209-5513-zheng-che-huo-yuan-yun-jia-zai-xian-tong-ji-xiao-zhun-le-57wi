"""Unit tests for haul_feat_journal."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freight_bid_feats.bid_feature_assembler.contracts import (
    AssembledBidFrame,
    AssembledSampleRow,
)
from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_feat_journal import HaulFeatJournalService


def _fake_frame(req_id: str, edition_id: str, cfg_hash: str, fb: int = 0, lk: int = 0) -> AssembledBidFrame:
    row = AssembledSampleRow(
        sample_id="S1",
        feature_vector=(0.2, 0.3, 0.4, 1.1, 1.0, 4.5),
        validity_mask=(1, 1, 1, 1, 1, 1),
        is_padding=False,
        all_missing=False,
        ood_rejected=False,
        resolved_scope="lane",
        config_hash=cfg_hash,
    )
    return AssembledBidFrame(
        request_id=req_id,
        edition_id=edition_id,
        config_hash=cfg_hash,
        status_code="VALID_FRAME",
        valid_sample_count=1,
        padded_slot_count=0,
        all_missing_count=0,
        fallback_count=fb,
        leakage_rejected_count=lk,
        rows=(row,),
        frame_digest=f"digest_{req_id}",
        cache_hit=False,
    )


class TestHaulFeatJournal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.storage = FreightSqliteStorage(Path(self.tmp.name) / "journal.sqlite3")
        self.journal = HaulFeatJournalService(self.storage)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_records_and_queries_recent_entries(self) -> None:
        e1 = self.journal.record_frame(_fake_frame("R1", "ed1", "hash1", fb=1, lk=0))
        e2 = self.journal.record_frame(_fake_frame("R2", "ed2", "hash2", fb=0, lk=2))
        self.assertGreater(e2.audit_id, e1.audit_id)
        recent = self.journal.recent_entries(limit=5)
        self.assertEqual([r.request_id for r in recent], ["R2", "R1"])

    def test_filters_entries_by_config_hash(self) -> None:
        self.journal.record_frame(_fake_frame("R1", "ed1", "hash1"))
        self.journal.record_frame(_fake_frame("R2", "ed2", "hash2"))
        filtered = self.journal.recent_entries(limit=10, config_hash="hash1")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].request_id, "R1")

    def test_summary_aggregates_fallbacks_and_leakage_counts(self) -> None:
        self.journal.record_frame(_fake_frame("R1", "ed1", "hash1", fb=2, lk=1))
        self.journal.record_frame(_fake_frame("R2", "ed2", "hash2", fb=3, lk=4))
        summary = self.journal.summary()
        self.assertEqual(summary.total_frames, 2)
        self.assertEqual(summary.total_fallbacks, 5)
        self.assertEqual(summary.total_leakage_blocks, 5)
        self.assertEqual(summary.distinct_config_hashes, ("hash1", "hash2"))
        self.assertEqual(summary.latest_config_hash, "hash2")

    def test_empty_journal_summary_safe(self) -> None:
        summary = self.journal.summary()
        self.assertEqual(summary.total_frames, 0)
        self.assertIsNone(summary.latest_edition_id)

    def test_limit_clamped_safely(self) -> None:
        self.journal.record_frame(_fake_frame("R1", "ed1", "hash1"))
        res = self.journal.recent_entries(limit=-5)
        self.assertEqual(len(res), 1)

    def test_persists_across_storage_reopen(self) -> None:
        db_file = Path(self.tmp.name) / "journal.sqlite3"
        self.journal.record_frame(_fake_frame("PERSIST-1", "ed1", "hash1"))
        reopened = HaulFeatJournalService(FreightSqliteStorage(db_file))
        entries = reopened.recent_entries(limit=5)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].request_id, "PERSIST-1")


if __name__ == "__main__":
    unittest.main()
