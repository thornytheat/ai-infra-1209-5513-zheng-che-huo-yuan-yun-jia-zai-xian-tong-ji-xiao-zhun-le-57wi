"""Service facade for bid_feature_assembler."""

from __future__ import annotations

from typing import Sequence

from freight_bid_feats.bid_feature_assembler.contracts import (
    AssembledBidFrame,
    AssemblerInputItem,
)
from freight_bid_feats.bid_feature_assembler.frame_packer import BidFramePacker
from freight_bid_feats.haul_schema_registry.contracts import FeatureSchemaEdition


class BidFeatureAssemblerService:
    """Coordinates batch-invariant feature frame packing and config_hash cache invalidation."""

    def __init__(self) -> None:
        self._packer = BidFramePacker()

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

    def cache_stats(self) -> dict[str, int | str | None]:
        return {
            "active_config_hash": self._packer._active_config_hash,
            "row_cache_entries": len(self._packer._row_cache),
            "cache_hits": self._packer.cache_hits,
            "cache_misses": self._packer.cache_misses,
            "invalidation_count": self._packer.invalidation_count,
        }
