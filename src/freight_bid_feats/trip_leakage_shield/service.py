"""Service facade for trip_leakage_shield."""

from __future__ import annotations

from typing import Any, Sequence

from freight_bid_feats.trip_leakage_shield.contracts import LeakageCheckReport
from freight_bid_feats.trip_leakage_shield.pit_filter import PointInTimeTripFilter


class TripLeakageShieldService:
    """Guards feature assembly against future trip outcome leakage."""

    def __init__(self, strict_reject_mode: bool = False) -> None:
        self._filter = PointInTimeTripFilter(strict_reject_mode=strict_reject_mode)

    def guard_sample(
        self,
        sample_id: str,
        request_ts_utc: str,
        metadata: dict[str, Any],
        historical_events: Sequence[dict[str, Any]],
    ) -> LeakageCheckReport:
        return self._filter.inspect_and_filter(
            sample_id=sample_id,
            request_ts_utc=request_ts_utc,
            raw_metadata=metadata,
            raw_events=historical_events,
        )

    def compute_causal_oof_means(
        self,
        records: Sequence[tuple[str, str, str, float]],
    ) -> dict[str, float | None]:
        return self._filter.compute_oof_lane_means(records)
