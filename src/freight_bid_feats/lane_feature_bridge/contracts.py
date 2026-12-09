"""Contracts for cross-version freight haul snapshot bridging (v1 -> v2 corridor vector)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LegacyHaulSnapshot:
    """Incoming driver bid request snapshot (supports v1 legacy or v2 fields)."""

    sample_id: str
    lane_code: str
    province_pair: str
    request_ts_utc: str
    schema_version: str = "v1"
    distance_km: float | None = None
    cargo_tons: float | None = None
    axle_count: int | None = None
    estimated_toll_yuan: float | None = None
    quoted_rate_yuan: float | None = None
    historical_events: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "LegacyHaulSnapshot":
        def _opt_float(val: Any) -> float | None:
            if val is None or val == "" or val == "N/A":
                return None
            return float(val)

        def _opt_int(val: Any) -> int | None:
            if val is None or val == "" or val == "N/A":
                return None
            return int(val)

        return cls(
            sample_id=str(raw["sample_id"]),
            lane_code=str(raw.get("lane_code", "UNKNOWN_LANE")),
            province_pair=str(raw.get("province_pair", "UNKNOWN_PROV")),
            request_ts_utc=str(raw["request_ts_utc"]),
            schema_version=str(raw.get("schema_version", "v1")),
            distance_km=_opt_float(raw.get("distance_km")),
            cargo_tons=_opt_float(raw.get("cargo_tons")),
            axle_count=_opt_int(raw.get("axle_count")),
            estimated_toll_yuan=_opt_float(raw.get("estimated_toll_yuan")),
            quoted_rate_yuan=_opt_float(raw.get("quoted_rate_yuan")),
            historical_events=tuple(raw.get("historical_events") or ()),
            metadata=dict(raw.get("metadata") or {}),
        )


@dataclass(frozen=True)
class BridgedCorridorFeatures:
    """Version-aligned corridor feature vector emitted by lane_feature_bridge."""

    sample_id: str
    lane_code: str
    province_pair: str
    source_version: str
    target_edition_id: str
    config_hash: str
    norm_distance_km: float | None
    ton_km_density: float | None
    axle_load_ratio: float | None
    toll_per_km: float | None
    corridor_bin_idx: int
    cache_hit: bool
    bridge_notes: tuple[str, ...] = ()

    def to_feature_map(self) -> dict[str, float | None]:
        return {
            "norm_distance_km": self.norm_distance_km,
            "ton_km_density": self.ton_km_density,
            "axle_load_ratio": self.axle_load_ratio,
            "toll_per_km": self.toll_per_km,
            "corridor_bin_idx": float(self.corridor_bin_idx),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "lane_code": self.lane_code,
            "province_pair": self.province_pair,
            "source_version": self.source_version,
            "target_edition_id": self.target_edition_id,
            "config_hash": self.config_hash,
            "norm_distance_km": self.norm_distance_km,
            "ton_km_density": self.ton_km_density,
            "axle_load_ratio": self.axle_load_ratio,
            "toll_per_km": self.toll_per_km,
            "corridor_bin_idx": self.corridor_bin_idx,
            "cache_hit": self.cache_hit,
            "bridge_notes": list(self.bridge_notes),
        }
