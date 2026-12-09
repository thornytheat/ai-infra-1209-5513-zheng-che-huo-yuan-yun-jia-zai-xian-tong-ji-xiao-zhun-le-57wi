"""Contracts for the peak-season mixed-batch runtime.

A mixed batch groups many independent whole-vehicle quotes (different lanes,
schema generations, missing fields and OOD cases). The runtime's core
invariant is that every per-quote outcome is exactly the outcome of computing
that quote alone ("独算"), regardless of batch order, neighbour composition
or padded empty slots.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from freight_bid_feats.bid_feature_assembler.contracts import AssembledSampleRow
from freight_bid_feats.cold_lane_fallback.contracts import FallbackResolution
from freight_bid_feats.trip_leakage_shield.contracts import LeakageCheckReport


@dataclass(frozen=True)
class QuoteOutcome:
    """Per-quote canonical result: final 6-d feature row plus cold-start/OOD decision."""

    quote_id: str
    sample_id: str
    edition_id: str
    config_hash: str
    feature_vector: tuple[float, ...]
    validity_mask: tuple[int, ...]
    status_code: str
    all_missing: bool
    is_padding: bool
    ood_rejected: bool
    ood_distance: float
    raw_confidence: float
    calibrated_confidence: float
    resolved_scope: str
    resolved_key: str
    fallback_reason: str
    prior_rate_per_km: float
    prior_toll_per_km: float
    leakage_blocked: bool
    historical_mean_rate: float | None
    rejected_future_events: int
    row_digest: str | None = None

    @classmethod
    def from_parts(
        cls,
        *,
        quote_id: str,
        edition_id: str,
        row: AssembledSampleRow,
        fallback: FallbackResolution,
        leakage: LeakageCheckReport,
        status_code: str,
        row_digest: str | None = None,
    ) -> "QuoteOutcome":
        return cls(
            quote_id=quote_id,
            sample_id=row.sample_id,
            edition_id=edition_id,
            config_hash=row.config_hash,
            feature_vector=row.feature_vector,
            validity_mask=row.validity_mask,
            status_code=status_code,
            all_missing=row.all_missing,
            is_padding=row.is_padding,
            ood_rejected=row.ood_rejected,
            ood_distance=fallback.ood_distance,
            raw_confidence=fallback.raw_confidence,
            calibrated_confidence=fallback.calibrated_confidence,
            resolved_scope=row.resolved_scope if row.resolved_scope != "PAD" else fallback.resolved_scope,
            resolved_key=fallback.resolved_key,
            fallback_reason=fallback.fallback_reason,
            prior_rate_per_km=fallback.prior_rate_per_km,
            prior_toll_per_km=fallback.prior_toll_per_km,
            leakage_blocked=leakage.leakage_blocked,
            historical_mean_rate=leakage.historical_mean_rate,
            rejected_future_events=leakage.rejected_future_events,
            row_digest=row_digest,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "quote_id": self.quote_id,
            "sample_id": self.sample_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "feature_vector": list(self.feature_vector),
            "validity_mask": list(self.validity_mask),
            "status_code": self.status_code,
            "all_missing": self.all_missing,
            "is_padding": self.is_padding,
            "ood_rejected": self.ood_rejected,
            "ood_distance": self.ood_distance,
            "raw_confidence": self.raw_confidence,
            "calibrated_confidence": self.calibrated_confidence,
            "resolved_scope": self.resolved_scope,
            "resolved_key": self.resolved_key,
            "fallback_reason": self.fallback_reason,
            "prior_rate_per_km": self.prior_rate_per_km,
            "prior_toll_per_km": self.prior_toll_per_km,
            "leakage_blocked": self.leakage_blocked,
            "historical_mean_rate": self.historical_mean_rate,
            "rejected_future_events": self.rejected_future_events,
            "row_digest": self.row_digest,
        }


@dataclass(frozen=True)
class MixedBatchReport:
    """Result of one ordered mixed-batch run."""

    request_id: str
    edition_id: str
    config_hash: str
    status_code: str
    total_slots: int
    sample_count: int
    padding_count: int
    all_missing_count: int
    fallback_count: int
    leakage_rejected_count: int
    ood_rejected_count: int
    frame_digest: str
    elapsed_seconds: float
    throughput_per_second: float
    chunk_size: int
    pad_to_batch: int | None
    persist_journal: bool
    journal_audit_id: int | None
    outcomes: tuple[QuoteOutcome, ...] = field(default_factory=tuple)
    cache_stats: dict[str, Any] = field(default_factory=dict)

    def outcome_by_sample(self) -> dict[str, QuoteOutcome]:
        return {o.sample_id: o for o in self.outcomes if not o.is_padding}

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "status_code": self.status_code,
            "total_slots": self.total_slots,
            "sample_count": self.sample_count,
            "padding_count": self.padding_count,
            "all_missing_count": self.all_missing_count,
            "fallback_count": self.fallback_count,
            "leakage_rejected_count": self.leakage_rejected_count,
            "ood_rejected_count": self.ood_rejected_count,
            "frame_digest": self.frame_digest,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "throughput_per_second": round(self.throughput_per_second, 1),
            "chunk_size": self.chunk_size,
            "pad_to_batch": self.pad_to_batch,
            "persist_journal": self.persist_journal,
            "journal_audit_id": self.journal_audit_id,
            "cache_stats": self.cache_stats,
            "outcomes": [o.to_dict() for o in self.outcomes],
        }
