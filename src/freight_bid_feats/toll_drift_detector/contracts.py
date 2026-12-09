"""Contracts for Welford streaming moments and PSI drift evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WelfordSummary:
    """Numerically stable summary statistics produced by Welford's single-pass algorithm."""

    count: int
    mean: float
    variance: float
    stddev: float
    is_constant: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "variance": self.variance,
            "stddev": self.stddev,
            "is_constant": self.is_constant,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class DriftEvaluationResult:
    """Outcome of toll/distance distribution drift and z-score outlier check."""

    feature_name: str
    baseline_summary: WelfordSummary
    current_summary: WelfordSummary
    psi_score: float
    max_abs_zscore: float
    drift_alert: bool
    drift_severity: str
    normalized_values: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_name": self.feature_name,
            "baseline_summary": self.baseline_summary.to_dict(),
            "current_summary": self.current_summary.to_dict(),
            "psi_score": self.psi_score,
            "max_abs_zscore": self.max_abs_zscore,
            "drift_alert": self.drift_alert,
            "drift_severity": self.drift_severity,
            "normalized_values": list(self.normalized_values),
        }
