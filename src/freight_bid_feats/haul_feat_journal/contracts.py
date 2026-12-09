"""Contracts for SQLite WAL freight feature lineage audit records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HaulJournalEntry:
    """Single immutable audit record for an assembled freight bid feature frame."""

    audit_id: int
    request_id: str
    edition_id: str
    config_hash: str
    frame_digest: str
    batch_size: int
    fallback_count: int
    leakage_rejected: int
    status_code: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "audit_id": self.audit_id,
            "request_id": self.request_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "frame_digest": self.frame_digest,
            "batch_size": self.batch_size,
            "fallback_count": self.fallback_count,
            "leakage_rejected": self.leakage_rejected,
            "status_code": self.status_code,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class LineageSummary:
    """Aggregated audit metrics partitioned by schema edition and config_hash."""

    total_frames: int
    distinct_config_hashes: tuple[str, ...]
    total_fallbacks: int
    total_leakage_blocks: int
    latest_edition_id: str | None
    latest_config_hash: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_frames": self.total_frames,
            "distinct_config_hashes": list(self.distinct_config_hashes),
            "total_fallbacks": self.total_fallbacks,
            "total_leakage_blocks": self.total_leakage_blocks,
            "latest_edition_id": self.latest_edition_id,
            "latest_config_hash": self.latest_config_hash,
        }
