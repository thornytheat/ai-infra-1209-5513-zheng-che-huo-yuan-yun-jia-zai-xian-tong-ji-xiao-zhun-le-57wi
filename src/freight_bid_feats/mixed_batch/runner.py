"""High-throughput, batch-invariant mixed-batch runner.

The runner is the peak-season entry point for batches of thousands of mixed
whole-vehicle quotes. It evaluates every quote through the SAME pure
per-sample stages as the single-quote path (bridge -> PIT leakage ->
hierarchical cold-start/OOD -> strict-mask row packing), but skips per-item
content-hash cache keys and serializes the frame payload only once.

Invariants guaranteed here:

* order independence -- shuffling inputs only permutes outcomes;
* padding isolation -- ``pad_to_batch`` empty slots never touch real rows;
* solo equivalence -- each ``QuoteOutcome`` matches
  ``FreightFeatureEngine.assemble_bid_requests`` on a one-quote batch,
  including ``ood_rejected`` and calibrated confidence;
* bounded memory -- caches are LRU-bounded and the hot path retains compact
  outcomes instead of duplicated dict trees.
"""

from __future__ import annotations

import time
from typing import Any, Sequence

from freight_bid_feats.bid_feature_assembler.contracts import AssemblerInputItem
from freight_bid_feats.mixed_batch.contracts import MixedBatchReport, QuoteOutcome
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition
from freight_bid_feats.lane_feature_bridge.contracts import LegacyHaulSnapshot


class MixedBatchRunner:
    """Runs mixed quote batches with strict per-quote invariance."""

    def __init__(self, engine: Any, default_chunk_size: int = 256) -> None:
        self._engine = engine
        self.default_chunk_size = max(1, int(default_chunk_size))
        self.last_report: MixedBatchReport | None = None

    # ------------------------------------------------------------------
    # Per-quote canonical evaluation (also the solo reference primitive)
    # ------------------------------------------------------------------
    def build_pipeline_parts(
        self,
        raw: dict[str, Any] | LegacyHaulSnapshot,
        edition: FeatureSchemaEdition,
    ) -> tuple[LegacyHaulSnapshot, Any, Any, AssemblerInputItem]:
        snap = raw if isinstance(raw, LegacyHaulSnapshot) else LegacyHaulSnapshot.from_dict(raw)
        bridged = self._engine.bridge.bridge_direct(snap, edition)
        leakage = self._engine.leakage_shield.guard_sample(
            sample_id=snap.sample_id,
            request_ts_utc=snap.request_ts_utc,
            metadata=snap.metadata,
            historical_events=snap.historical_events,
        )
        fallback = self._engine.fallback.resolve_fallback(
            sample_id=snap.sample_id,
            lane_code=snap.lane_code,
            province_pair=snap.province_pair,
            observed_toll_per_km=bridged.toll_per_km,
            historical_mean_rate=leakage.historical_mean_rate,
            distance_km=snap.distance_km,
            edition=edition,
        )
        item = AssemblerInputItem(bridged=bridged, leakage=leakage, fallback=fallback)
        return snap, leakage, fallback, item

    def evaluate_one(
        self,
        raw: dict[str, Any] | LegacyHaulSnapshot,
        edition: FeatureSchemaEdition,
        quote_id: str | None = None,
    ) -> QuoteOutcome:
        """Evaluate a single quote through the mixed runner's canonical path."""
        snap, leakage, fallback, item = self.build_pipeline_parts(raw, edition)
        row = self._engine.assembler.pack_row_direct(item, edition)
        row_status = (
            "PADDING"
            if row.is_padding
            else ("ALL_MISSING_FEATURES" if row.all_missing else "VALID_ROW")
        )
        return QuoteOutcome.from_parts(
            quote_id=quote_id or snap.sample_id,
            edition_id=edition.edition_id,
            row=row,
            fallback=fallback,
            leakage=leakage,
            status_code=row_status,
        )

    # ------------------------------------------------------------------
    # Batch entry point
    # ------------------------------------------------------------------
    def run_mixed_batch(
        self,
        request_id: str,
        raw_snapshots: Sequence[dict[str, Any] | LegacyHaulSnapshot],
        edition: FeatureSchemaEdition | None = None,
        pad_to_batch: int | None = None,
        chunk_size: int | None = None,
        persist_journal: bool = True,
        quote_ids: Sequence[str] | None = None,
    ) -> MixedBatchReport:
        edition = edition or self._engine.registry.current_edition()
        chunk = max(1, int(chunk_size or self.default_chunk_size))
        started = time.perf_counter()

        items: list[AssemblerInputItem] = []
        metas: list[tuple[Any, Any]] = []  # (leakage report, fallback resolution) aligned to items
        total = len(raw_snapshots)
        for start in range(0, total, chunk):
            for idx in range(start, min(start + chunk, total)):
                snap, leakage, fallback, item = self.build_pipeline_parts(raw_snapshots[idx], edition)
                items.append(item)
                metas.append((leakage, fallback))

        frame = self._engine.assembler.assemble_frame_fast(
            request_id=request_id,
            items=items,
            edition=edition,
            pad_to_batch=pad_to_batch,
        )

        outcomes: list[QuoteOutcome] = []
        for idx, row in enumerate(frame.rows):
            if idx < len(items):
                leakage, fallback = metas[idx]
                qid = quote_ids[idx] if quote_ids is not None and idx < len(quote_ids) else row.sample_id
                row_status = (
                    "ALL_MISSING_FEATURES" if row.all_missing and not row.is_padding else "VALID_ROW"
                )
                outcomes.append(
                    QuoteOutcome.from_parts(
                        quote_id=qid,
                        edition_id=edition.edition_id,
                        row=row,
                        fallback=fallback,
                        leakage=leakage,
                        status_code=row_status,
                    )
                )
            else:
                outcomes.append(_padding_outcome(row, edition.edition_id))

        journal_audit_id: int | None = None
        if persist_journal:
            frame_dict = frame.to_dict()
            entry = self._engine.journal.record_frame(frame, payload_dict=frame_dict)
            journal_audit_id = int(entry.audit_id)

        elapsed = time.perf_counter() - started
        sample_count = frame.valid_sample_count
        ood_count = sum(1 for o in outcomes if o.ood_rejected and not o.is_padding)
        report = MixedBatchReport(
            request_id=request_id,
            edition_id=frame.edition_id,
            config_hash=frame.config_hash,
            status_code=frame.status_code,
            total_slots=len(frame.rows),
            sample_count=sample_count,
            padding_count=frame.padded_slot_count,
            all_missing_count=frame.all_missing_count,
            fallback_count=frame.fallback_count,
            leakage_rejected_count=frame.leakage_rejected_count,
            ood_rejected_count=ood_count,
            frame_digest=frame.frame_digest,
            elapsed_seconds=elapsed,
            throughput_per_second=(sample_count / elapsed) if elapsed > 0 else float(sample_count),
            chunk_size=chunk,
            pad_to_batch=pad_to_batch,
            persist_journal=persist_journal,
            journal_audit_id=journal_audit_id,
            outcomes=tuple(outcomes),
            cache_stats=self._safe_cache_stats(),
        )
        self.last_report = report
        return report

    # Convenience aliases for alternate caller naming.
    run_batch = run_mixed_batch
    process_batch = run_mixed_batch
    run = run_mixed_batch

    def _safe_cache_stats(self) -> dict[str, Any]:
        try:
            return {
                "bridge": self._engine.bridge.cache_stats(),
                "assembler": self._engine.assembler.cache_stats(),
            }
        except Exception:  # pragma: no cover - defensive for duck-typed engines
            return {}


def _padding_outcome(row: Any, edition_id: str) -> QuoteOutcome:
    return QuoteOutcome(
        quote_id=row.sample_id,
        sample_id=row.sample_id,
        edition_id=edition_id,
        config_hash=row.config_hash,
        feature_vector=row.feature_vector,
        validity_mask=row.validity_mask,
        status_code="PADDING",
        all_missing=True,
        is_padding=True,
        ood_rejected=False,
        ood_distance=0.0,
        raw_confidence=0.0,
        calibrated_confidence=0.0,
        resolved_scope="PAD",
        resolved_key="",
        fallback_reason="PADDING_SLOT",
        prior_rate_per_km=0.0,
        prior_toll_per_km=0.0,
        leakage_blocked=False,
        historical_mean_rate=None,
        rejected_future_events=0,
    )
