"""Service facade for haul_feat_journal."""

from __future__ import annotations

from typing import Any

from freight_bid_feats.bid_feature_assembler.contracts import AssembledBidFrame
from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_feat_journal.contracts import (
    HaulJournalEntry,
    LineageSummary,
)
from freight_bid_feats.haul_feat_journal.lineage_ledger import HaulLineageLedger


class HaulFeatJournalService:
    """Records and queries feature frame provenance and fallback/leakage counts."""

    def __init__(self, storage: FreightSqliteStorage) -> None:
        self._ledger = HaulLineageLedger(storage)

    def record_frame(
        self,
        frame: AssembledBidFrame,
        payload_dict: dict[str, Any] | None = None,
    ) -> HaulJournalEntry:
        return self._ledger.append_frame(frame, payload_dict=payload_dict)

    def recent_entries(self, limit: int = 20, config_hash: str | None = None) -> list[HaulJournalEntry]:
        return self._ledger.fetch_recent(limit=limit, config_hash=config_hash)

    def summary(self) -> LineageSummary:
        return self._ledger.summarize()
