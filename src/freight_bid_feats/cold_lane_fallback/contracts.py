"""Contracts for hierarchical cold-lane fallback priors and calibrated OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HierarchicalLanePrior:
    """Reference statistical prior at lane, province_pair, or global granularity."""

    scope_level: str  # "lane" | "province_pair" | "global"
    scope_key: str
    config_hash: str
    mean_rate_per_km: float
    std_rate_per_km: float
    mean_toll_per_km: float
    std_toll_per_km: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope_level": self.scope_level,
            "scope_key": self.scope_key,
            "config_hash": self.config_hash,
            "mean_rate_per_km": self.mean_rate_per_km,
            "std_rate_per_km": self.std_rate_per_km,
            "mean_toll_per_km": self.mean_toll_per_km,
            "std_toll_per_km": self.std_toll_per_km,
            "sample_count": self.sample_count,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HierarchicalLanePrior":
        return cls(
            scope_level=str(raw["scope_level"]),
            scope_key=str(raw["scope_key"]),
            config_hash=str(raw["config_hash"]),
            mean_rate_per_km=float(raw["mean_rate_per_km"]),
            std_rate_per_km=float(raw["std_rate_per_km"]),
            mean_toll_per_km=float(raw["mean_toll_per_km"]),
            std_toll_per_km=float(raw["std_toll_per_km"]),
            sample_count=int(raw["sample_count"]),
        )


@dataclass(frozen=True)
class FallbackResolution:
    """Resolved fallback prior, calibrated confidence, and OOD rejection flag."""

    sample_id: str
    resolved_scope: str
    resolved_key: str
    prior_rate_per_km: float
    prior_toll_per_km: float
    ood_distance: float
    ood_rejected: bool
    raw_confidence: float
    calibrated_confidence: float
    fallback_reason: str
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "resolved_scope": self.resolved_scope,
            "resolved_key": self.resolved_key,
            "prior_rate_per_km": self.prior_rate_per_km,
            "prior_toll_per_km": self.prior_toll_per_km,
            "ood_distance": self.ood_distance,
            "ood_rejected": self.ood_rejected,
            "raw_confidence": self.raw_confidence,
            "calibrated_confidence": self.calibrated_confidence,
            "fallback_reason": self.fallback_reason,
            "config_hash": self.config_hash,
        }
