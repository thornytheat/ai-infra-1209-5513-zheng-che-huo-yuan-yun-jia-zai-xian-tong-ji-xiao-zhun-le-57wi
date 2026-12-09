"""Welford online moments (immune to 1e5 offset & constant rows) and smoothed PSI monitor."""

from __future__ import annotations

import math
from typing import Sequence

from freight_bid_feats.toll_drift_detector.contracts import (
    DriftEvaluationResult,
    WelfordSummary,
)


class WelfordPsiAnalyzer:
    """Computes stable Welford z-scores (TRAP-32) and smoothed Population Stability Index."""

    def __init__(self, eps: float = 1e-8, psi_warn: float = 0.15, psi_critical: float = 0.25) -> None:
        self._eps = eps
        self._psi_warn = psi_warn
        self._psi_critical = psi_critical

    def summarize(self, values: Sequence[float | None]) -> WelfordSummary:
        """Run single-pass Welford mean/M2 reduction filtering non-finite and missing inputs."""
        clean = [float(v) for v in values if v is not None and math.isfinite(float(v))]
        if not clean:
            return WelfordSummary(
                count=0,
                mean=0.0,
                variance=0.0,
                stddev=math.sqrt(self._eps),
                is_constant=True,
                status_code="EMPTY_SERIES",
            )

        count = 0
        mean = 0.0
        m2 = 0.0
        for x in clean:
            count += 1
            delta = x - mean
            mean += delta / count
            delta2 = x - mean
            m2 += delta * delta2

        # Clamp non-negative variance; TRAP-32 avoids E[x^2] - E[x]^2 catastrophic cancellation
        variance = max(0.0, m2 / count) if count > 0 else 0.0
        is_constant = variance <= 1e-18
        stddev = math.sqrt(variance + self._eps)
        return WelfordSummary(
            count=count,
            mean=mean,
            variance=variance,
            stddev=stddev,
            is_constant=is_constant,
            status_code="CONSTANT_SERIES" if is_constant else "VALID",
        )

    def normalize_with_summary(
        self,
        values: Sequence[float | None],
        ref_summary: WelfordSummary,
    ) -> tuple[float, ...]:
        """Z-score normalize values using reference summary with eps inside sqrt(var + eps)."""
        if ref_summary.count == 0:
            return tuple(0.0 for _ in values)
        denom = math.sqrt(max(0.0, ref_summary.variance) + self._eps)
        out: list[float] = []
        for val in values:
            if val is None or not math.isfinite(float(val)):
                out.append(0.0)
            else:
                out.append(round((float(val) - ref_summary.mean) / denom, 8))
        return tuple(out)

    def compute_psi(
        self,
        baseline: Sequence[float | None],
        current: Sequence[float | None],
        num_bins: int = 8,
    ) -> float:
        """Compute Laplace-smoothed PSI across quantile/range buckets."""
        base_clean = sorted(float(v) for v in baseline if v is not None and math.isfinite(float(v)))
        curr_clean = [float(v) for v in current if v is not None and math.isfinite(float(v))]
        if not base_clean or not curr_clean:
            return 0.0

        lo, hi = base_clean[0], base_clean[-1]
        if math.isclose(lo, hi, rel_tol=1e-12, abs_tol=1e-12):
            # Constant baseline: measure fraction of current points outside tolerance band
            outside = sum(1 for x in curr_clean if not math.isclose(x, lo, rel_tol=1e-9, abs_tol=1e-9))
            return round((outside / len(curr_clean)) * 2.0, 6)

        edges = [lo + (hi - lo) * (i / num_bins) for i in range(num_bins + 1)]
        base_counts = [0.0] * num_bins
        curr_counts = [0.0] * num_bins

        def _bucket(val: float) -> int:
            if val <= edges[0]:
                return 0
            if val >= edges[-1]:
                return num_bins - 1
            pos = int((val - lo) / (hi - lo) * num_bins)
            return max(0, min(num_bins - 1, pos))

        for x in base_clean:
            base_counts[_bucket(x)] += 1.0
        for x in curr_clean:
            curr_counts[_bucket(x)] += 1.0

        alpha = 0.5
        base_total = len(base_clean) + alpha * num_bins
        curr_total = len(curr_clean) + alpha * num_bins
        psi = 0.0
        for b_cnt, c_cnt in zip(base_counts, curr_counts):
            p_b = (b_cnt + alpha) / base_total
            p_c = (c_cnt + alpha) / curr_total
            psi += (p_c - p_b) * math.log(p_c / p_b)
        return round(max(0.0, psi), 6)

    def evaluate(
        self,
        feature_name: str,
        baseline: Sequence[float | None],
        current: Sequence[float | None],
    ) -> DriftEvaluationResult:
        base_summary = self.summarize(baseline)
        curr_summary = self.summarize(current)
        normed = self.normalize_with_summary(current, base_summary)
        psi = self.compute_psi(baseline, current)
        max_z = round(max((abs(z) for z in normed), default=0.0), 6)
        if psi >= self._psi_critical:
            severity = "CRITICAL"
            alert = True
        elif psi >= self._psi_warn:
            severity = "WARN"
            alert = True
        else:
            severity = "NOMINAL"
            alert = False
        return DriftEvaluationResult(
            feature_name=feature_name,
            baseline_summary=base_summary,
            current_summary=curr_summary,
            psi_score=psi,
            max_abs_zscore=max_z,
            drift_alert=alert,
            drift_severity=severity,
            normalized_values=normed,
        )
