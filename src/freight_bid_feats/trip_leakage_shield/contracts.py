"""Contracts for point-in-time trip anti-leakage verification and OOF historical rate encoding."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


FORBIDDEN_POST_DISPATCH_KEYS = frozenset({
    "actual_unload_ts",
    "final_settlement_yuan",
    "delay_penalty_yuan",
    "post_trip_rating",
    "delivery_receipt_ts",
})


@dataclass(frozen=True)
class PointInTimeTripEvent:
    """Historical haul event candidate used for point-in-time lane statistics."""

    event_id: str
    lane_code: str
    event_ts_utc: str
    settled_rate_yuan: float | None = None
    is_completed: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PointInTimeTripEvent":
        val = raw.get("settled_rate_yuan")
        rate = None if val is None or val == "" else float(val)
        return cls(
            event_id=str(raw.get("event_id", "")),
            lane_code=str(raw.get("lane_code", "")),
            event_ts_utc=str(raw.get("event_ts_utc", "")),
            settled_rate_yuan=rate,
            is_completed=bool(raw.get("is_completed", True)),
        )


@dataclass(frozen=True)
class LeakageCheckReport:
    """Audit output of point-in-time filtering and OOF rate calculation."""

    sample_id: str
    request_ts_utc: str
    retained_events: tuple[PointInTimeTripEvent, ...]
    rejected_future_events: int
    rejected_forbidden_fields: tuple[str, ...]
    historical_mean_rate: float | None
    leakage_blocked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "request_ts_utc": self.request_ts_utc,
            "retained_count": len(self.retained_events),
            "rejected_future_events": self.rejected_future_events,
            "rejected_forbidden_fields": list(self.rejected_forbidden_fields),
            "historical_mean_rate": self.historical_mean_rate,
            "leakage_blocked": self.leakage_blocked,
        }
