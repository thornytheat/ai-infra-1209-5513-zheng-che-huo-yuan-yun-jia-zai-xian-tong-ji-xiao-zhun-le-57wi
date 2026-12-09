"""Service facade for toll_drift_detector."""

from __future__ import annotations

from typing import Sequence

from freight_bid_feats.toll_drift_detector.contracts import (
    DriftEvaluationResult,
    WelfordSummary,
)
from freight_bid_feats.toll_drift_detector.welford_psi import WelfordPsiAnalyzer


class TollDriftDetectorService:
    """Exposes Welford statistical summarization and toll/corridor PSI monitoring."""

    def __init__(self, eps: float = 1e-8, psi_warn: float = 0.15, psi_critical: float = 0.25) -> None:
        self._analyzer = WelfordPsiAnalyzer(eps=eps, psi_warn=psi_warn, psi_critical=psi_critical)

    def summarize_series(self, values: Sequence[float | None]) -> WelfordSummary:
        return self._analyzer.summarize(values)

    def normalize_series(
        self,
        values: Sequence[float | None],
        reference: WelfordSummary,
    ) -> tuple[float, ...]:
        return self._analyzer.normalize_with_summary(values, reference)

    def evaluate_drift(
        self,
        feature_name: str,
        baseline: Sequence[float | None],
        current: Sequence[float | None],
    ) -> DriftEvaluationResult:
        return self._analyzer.evaluate(feature_name=feature_name, baseline=baseline, current=current)
