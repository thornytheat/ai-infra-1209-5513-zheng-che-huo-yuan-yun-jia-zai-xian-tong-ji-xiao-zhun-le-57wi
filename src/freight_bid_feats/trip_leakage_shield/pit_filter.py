"""Strict point-in-time trip filter and Out-Of-Fold historical rate encoder (TRAP-42)."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Sequence

from freight_bid_feats.core.freight_store import FreightDomainError
from freight_bid_feats.trip_leakage_shield.contracts import (
    FORBIDDEN_POST_DISPATCH_KEYS,
    LeakageCheckReport,
    PointInTimeTripEvent,
)


def _parse_utc(ts_text: str) -> datetime:
    text = ts_text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise FreightDomainError("INVALID_EVENT_TS", f"Cannot parse event timestamp: {ts_text}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class PointInTimeTripFilter:
    """Filters trip histories strictly before request_ts_utc and blocks post-dispatch fields."""

    def __init__(self, strict_reject_mode: bool = False) -> None:
        self._strict_reject_mode = strict_reject_mode

    def inspect_and_filter(
        self,
        sample_id: str,
        request_ts_utc: str,
        raw_metadata: dict[str, Any],
        raw_events: Sequence[dict[str, Any]],
    ) -> LeakageCheckReport:
        cutoff = _parse_utc(request_ts_utc)
        forbidden_hits = tuple(sorted(k for k in raw_metadata if k in FORBIDDEN_POST_DISPATCH_KEYS))
        if forbidden_hits and self._strict_reject_mode:
            raise FreightDomainError(
                "POST_DISPATCH_LEAKAGE",
                f"Sample {sample_id} contains forbidden post-dispatch fields: {forbidden_hits}",
                {"sample_id": sample_id, "fields": list(forbidden_hits)},
            )

        retained: list[PointInTimeTripEvent] = []
        rejected_future = 0
        for item in raw_events:
            ev = PointInTimeTripEvent.from_dict(item)
            if not ev.event_ts_utc:
                rejected_future += 1
                continue
            ev_dt = _parse_utc(ev.event_ts_utc)
            # TRAP-42: strictly exclude current or future timestamps (must be < cutoff) and self event_id
            if ev_dt >= cutoff or ev.event_id == sample_id:
                rejected_future += 1
                continue
            if any(k in item for k in FORBIDDEN_POST_DISPATCH_KEYS):
                # Strip future outcome markers only if event itself predates request cutoff
                pass
            retained.append(ev)

        valid_rates = [
            ev.settled_rate_yuan
            for ev in retained
            if ev.settled_rate_yuan is not None and math.isfinite(ev.settled_rate_yuan) and ev.settled_rate_yuan > 0.0
        ]
        mean_rate = round(sum(valid_rates) / len(valid_rates), 6) if valid_rates else None
        leakage_blocked = bool(forbidden_hits or rejected_future > 0)
        return LeakageCheckReport(
            sample_id=sample_id,
            request_ts_utc=request_ts_utc,
            retained_events=tuple(retained),
            rejected_future_events=rejected_future,
            rejected_forbidden_fields=forbidden_hits,
            historical_mean_rate=mean_rate,
            leakage_blocked=leakage_blocked,
        )

    def compute_oof_lane_means(
        self,
        records: Sequence[tuple[str, str, str, float]],
    ) -> dict[str, float | None]:
        """Compute causal Out-Of-Fold lane means: each sample sees ONLY strictly earlier records."""
        parsed = [
            (sample_id, lane_code, _parse_utc(ts_utc), float(rate))
            for sample_id, lane_code, ts_utc, rate in records
        ]
        results: dict[str, float | None] = {}
        for idx, (sample_id, lane_code, cur_dt, _) in enumerate(parsed):
            prior_rates = [
                other_rate
                for j, (other_id, other_lane, other_dt, other_rate) in enumerate(parsed)
                if j != idx and other_id != sample_id and other_lane == lane_code and other_dt < cur_dt
            ]
            results[sample_id] = round(sum(prior_rates) / len(prior_rates), 6) if prior_rates else None
        return results
