"""Service facade for bid_feature_assembler."""

from __future__ import annotations

from typing import Sequence

from freight_bid_feats.bid_feature_assembler.contracts import (
    AssembledBidFrame,
    AssembledSampleRow,
    AssemblerInputItem,
)
from freight_bid_feats.bid_feature_assembler.frame_packer import BidFramePacker
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition


class BidFeatureAssemblerService:
    """Coordinates batch-invariant feature frame packing and config_hash cache invalidation."""

    def __init__(self, cache_max_entries: int | None = None) -> None:
        self._packer = BidFramePacker(cache_max_entries=cache_max_entries)

    def on_schema_changed(self, edition: FeatureSchemaEdition) -> None:
        self._packer.invalidate_for_hash(edition.config_hash)

    def assemble_frame(
        self,
        request_id: str,
        items: Sequence[AssemblerInputItem],
        edition: FeatureSchemaEdition,
        pad_to_batch: int | None = None,
    ) -> AssembledBidFrame:
        return self._packer.assemble(
            request_id=request_id,
            items=items,
            edition=edition,
            pad_to_batch=pad_to_batch,
        )

    def assemble_frame_fast(
        self,
        request_id: str,
        items: Sequence[AssemblerInputItem],
        edition: FeatureSchemaEdition,
        pad_to_batch: int | None = None,
    ) -> AssembledBidFrame:
        """Cache-free, order-independent fast frame assembly for the mixed-batch runtime."""
        return self._packer.assemble_fast(
            request_id=request_id,
            items=items,
            edition=edition,
            pad_to_batch=pad_to_batch,
        )

    def pack_row_direct(
        self, item: AssemblerInputItem, edition: FeatureSchemaEdition
    ) -> AssembledSampleRow:
        return self._packer.pack_row_direct(item, edition)

    def cache_stats(self) -> dict[str, int | str | None]:
        return {
            "active_config_hash": self._packer._active_config_hash,
            "row_cache_entries": len(self._packer._row_cache),
            "cache_hits": self._packer.cache_hits,
            "cache_misses": self._packer.cache_misses,
            "invalidation_count": self._packer.invalidation_count,
            "cache_evictions": self._packer._row_cache.evictions,
            "cache_max_entries": self._packer._row_cache.max_entries,
        }
