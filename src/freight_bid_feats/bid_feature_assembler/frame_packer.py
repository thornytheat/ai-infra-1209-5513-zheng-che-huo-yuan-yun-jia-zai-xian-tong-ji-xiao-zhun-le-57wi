"""Batch-invariant frame packer with empty/all-missing tri-state guard and config_hash cache."""

from __future__ import annotations

import math
from typing import Sequence

from freight_bid_feats.bid_feature_assembler.contracts import (
    AssembledBidFrame,
    AssembledSampleRow,
    AssemblerInputItem,
)
from freight_bid_feats.core.bounded_cache import BoundedLRUCache
from freight_bid_feats.core.freight_store import canonical_digest
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition

_ZERO_VECTOR: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
_ZERO_MASK: tuple[int, ...] = (0, 0, 0, 0, 0, 0)


class BidFramePacker:
    """Packs per-sample features with strict padding isolation (TRAP-53) and empty safety (TRAP-43)."""

    def __init__(self, cache_max_entries: int | None = None) -> None:
        self._active_config_hash: str | None = None
        self._row_cache: BoundedLRUCache = BoundedLRUCache(max_entries=cache_max_entries, name="row_pack")
        self.invalidation_count: int = 0
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    def invalidate_for_hash(self, config_hash: str) -> bool:
        """Invalidate packed row cache when upstream schema config_hash changes (TRAP-54)."""
        if self._active_config_hash != config_hash:
            self._row_cache.clear()
            self._active_config_hash = config_hash
            self.invalidation_count += 1
            return True
        return False

    @staticmethod
    def _padding_row(sample_id: str, config_hash: str, pad_index: int | None = None) -> AssembledSampleRow:
        if pad_index is None:
            row_id = sample_id
        else:
            row_id = f"__PAD_{pad_index}__"
        return AssembledSampleRow(
            sample_id=row_id,
            feature_vector=_ZERO_VECTOR,
            validity_mask=_ZERO_MASK,
            is_padding=True,
            all_missing=True,
            ood_rejected=False,
            resolved_scope="PAD",
            config_hash=config_hash,
        )

    def _cache_key(self, item: AssemblerInputItem, edition: FeatureSchemaEdition) -> str:
        return canonical_digest(
            {
                "config_hash": edition.config_hash,
                "sample_id": item.bridged.sample_id,
                "norm_distance_km": item.bridged.norm_distance_km,
                "ton_km_density": item.bridged.ton_km_density,
                "axle_load_ratio": item.bridged.axle_load_ratio,
                "toll_per_km": item.bridged.toll_per_km,
                "corridor_bin_idx": item.bridged.corridor_bin_idx,
                "prior_rate_per_km": item.fallback.prior_rate_per_km,
                "historical_mean_rate": item.leakage.historical_mean_rate,
            }
        )

    def _build_row(self, item: AssemblerInputItem, edition: FeatureSchemaEdition) -> AssembledSampleRow:
        """Compute one sample's row independently of batch neighbours or padding length (TRAP-53)."""
        raw_slots = (
            item.bridged.norm_distance_km,
            item.bridged.ton_km_density,
            item.bridged.axle_load_ratio,
            item.bridged.toll_per_km,
            float(item.bridged.corridor_bin_idx) if item.bridged.corridor_bin_idx >= 0 else None,
            item.fallback.prior_rate_per_km,
        )
        # Note: first 4 slots reflect observed request attributes; slot 5 is bin, slot 6 is prior fallback
        observed_present = any(v is not None and math.isfinite(float(v)) for v in raw_slots[:4])
        vec: list[float] = []
        mask: list[int] = []
        for idx, val in enumerate(raw_slots):
            if val is not None and math.isfinite(float(val)):
                vec.append(round(float(val), 8))
                mask.append(1)
            else:
                # Impute missing toll_per_km from fallback prior if available, else 0.0 with mask=0
                if idx == 3 and item.fallback.prior_toll_per_km > 0.0:
                    vec.append(round(float(item.fallback.prior_toll_per_km), 8))
                    mask.append(0)
                else:
                    vec.append(0.0)
                    mask.append(0)

        return AssembledSampleRow(
            sample_id=item.bridged.sample_id,
            feature_vector=tuple(vec),
            validity_mask=tuple(mask),
            is_padding=False,
            all_missing=not observed_present,
            ood_rejected=item.fallback.ood_rejected,
            resolved_scope=item.fallback.resolved_scope,
            config_hash=edition.config_hash,
        )

    def pack_row_direct(
        self, item: AssemblerInputItem, edition: FeatureSchemaEdition
    ) -> AssembledSampleRow:
        """Cache-free row packing used by the high-throughput mixed-batch path."""
        if item.is_padding:
            return self._padding_row(item.bridged.sample_id, edition.config_hash)
        return self._build_row(item, edition)

    def _pack_single_item(self, item: AssemblerInputItem, edition: FeatureSchemaEdition) -> AssembledSampleRow:
        if item.is_padding:
            return self._padding_row(item.bridged.sample_id, edition.config_hash)

        cache_key = self._cache_key(item, edition)
        cached = self._row_cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return cached

        self.cache_misses += 1
        row = self._build_row(item, edition)
        self._row_cache[cache_key] = row
        return row

    def _apply_padding(
        self, packed_rows: list[AssembledSampleRow], pad_to_batch: int | None, config_hash: str
    ) -> int:
        pad_cnt = 0
        if pad_to_batch is not None and len(packed_rows) < pad_to_batch:
            for pad_idx in range(len(packed_rows), pad_to_batch):
                packed_rows.append(self._padding_row("", config_hash, pad_index=pad_idx))
                pad_cnt += 1
        return pad_cnt

    @staticmethod
    def _classify_status(valid_cnt: int, all_missing_cnt: int) -> str:
        if valid_cnt == 0:
            return "EMPTY_BATCH"
        if all_missing_cnt == valid_cnt:
            return "ALL_MISSING_FEATURES"
        if all_missing_cnt > 0:
            return "PARTIAL_MISSING_FEATURES"
        return "VALID_FRAME"

    def _finalize_frame(
        self,
        request_id: str,
        edition: FeatureSchemaEdition,
        packed_rows: list[AssembledSampleRow],
        pad_cnt: int,
        fallback_cnt: int,
        leak_cnt: int,
        valid_cnt: int,
        all_missing_cnt: int,
        cache_hit: bool,
    ) -> AssembledBidFrame:
        status = self._classify_status(valid_cnt, all_missing_cnt)
        non_pad_payload = [r.to_dict() for r in packed_rows if not r.is_padding]
        frame_digest = canonical_digest(
            {
                "edition_id": edition.edition_id,
                "config_hash": edition.config_hash,
                "status_code": status,
                "rows": non_pad_payload,
            }
        )
        return AssembledBidFrame(
            request_id=request_id,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            status_code=status,
            valid_sample_count=valid_cnt,
            padded_slot_count=pad_cnt,
            all_missing_count=all_missing_cnt,
            fallback_count=fallback_cnt,
            leakage_rejected_count=leak_cnt,
            rows=tuple(packed_rows),
            frame_digest=frame_digest,
            cache_hit=cache_hit,
        )

    def assemble(
        self,
        request_id: str,
        items: Sequence[AssemblerInputItem],
        edition: FeatureSchemaEdition,
        pad_to_batch: int | None = None,
    ) -> AssembledBidFrame:
        self.invalidate_for_hash(edition.config_hash)

        # TRAP-43: explicit empty batch tri-state
        if not items:
            empty_digest = canonical_digest({"request_id": request_id, "config_hash": edition.config_hash, "rows": []})
            return AssembledBidFrame(
                request_id=request_id,
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                status_code="EMPTY_BATCH",
                valid_sample_count=0,
                padded_slot_count=0,
                all_missing_count=0,
                fallback_count=0,
                leakage_rejected_count=0,
                rows=(),
                frame_digest=empty_digest,
                cache_hit=False,
            )

        hits_before = self.cache_hits
        packed_rows: list[AssembledSampleRow] = []
        fallback_cnt = 0
        leak_cnt = 0
        valid_cnt = 0
        pad_cnt = 0
        all_missing_cnt = 0

        # TRAP-53: each row is computed independently of batch neighbors or padding length
        for item in items:
            row = self._pack_single_item(item, edition)
            packed_rows.append(row)
            if row.is_padding:
                pad_cnt += 1
            else:
                valid_cnt += 1
                if row.all_missing:
                    all_missing_cnt += 1
                if item.fallback.resolved_scope != "lane":
                    fallback_cnt += 1
                if item.leakage.leakage_blocked:
                    leak_cnt += 1

        pad_cnt += self._apply_padding(packed_rows, pad_to_batch, edition.config_hash)

        cache_hit = (self.cache_hits > hits_before and self.cache_misses == 0) or (
            self.cache_hits - hits_before == valid_cnt and valid_cnt > 0
        )
        return self._finalize_frame(
            request_id=request_id,
            edition=edition,
            packed_rows=packed_rows,
            pad_cnt=pad_cnt,
            fallback_cnt=fallback_cnt,
            leak_cnt=leak_cnt,
            valid_cnt=valid_cnt,
            all_missing_cnt=all_missing_cnt,
            cache_hit=cache_hit,
        )

    def assemble_fast(
        self,
        request_id: str,
        items: Sequence[AssemblerInputItem],
        edition: FeatureSchemaEdition,
        pad_to_batch: int | None = None,
    ) -> AssembledBidFrame:
        """Cache-free batch assembly for the mixed-batch runtime.

        Every row is built by the exact same :meth:`_build_row` math as the
        cached path, so vectors/masks/digest are identical to :meth:`assemble`
        while avoiding per-item digest keys and unbounded cache retention.
        """
        self.invalidate_for_hash(edition.config_hash)
        if not items:
            empty_digest = canonical_digest({"request_id": request_id, "config_hash": edition.config_hash, "rows": []})
            return AssembledBidFrame(
                request_id=request_id,
                edition_id=edition.edition_id,
                config_hash=edition.config_hash,
                status_code="EMPTY_BATCH",
                valid_sample_count=0,
                padded_slot_count=0,
                all_missing_count=0,
                fallback_count=0,
                leakage_rejected_count=0,
                rows=(),
                frame_digest=empty_digest,
                cache_hit=False,
            )

        packed_rows: list[AssembledSampleRow] = []
        fallback_cnt = 0
        leak_cnt = 0
        valid_cnt = 0
        pad_cnt = 0
        all_missing_cnt = 0

        for item in items:
            row = self.pack_row_direct(item, edition)
            packed_rows.append(row)
            if row.is_padding:
                pad_cnt += 1
            else:
                valid_cnt += 1
                if row.all_missing:
                    all_missing_cnt += 1
                if item.fallback.resolved_scope != "lane":
                    fallback_cnt += 1
                if item.leakage.leakage_blocked:
                    leak_cnt += 1

        pad_cnt += self._apply_padding(packed_rows, pad_to_batch, edition.config_hash)
        return self._finalize_frame(
            request_id=request_id,
            edition=edition,
            packed_rows=packed_rows,
            pad_cnt=pad_cnt,
            fallback_cnt=fallback_cnt,
            leak_cnt=leak_cnt,
            valid_cnt=valid_cnt,
            all_missing_cnt=all_missing_cnt,
            cache_hit=False,
        )
