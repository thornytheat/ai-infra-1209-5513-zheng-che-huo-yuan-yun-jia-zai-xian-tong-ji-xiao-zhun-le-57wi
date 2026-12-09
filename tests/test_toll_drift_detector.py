"""Unit tests for toll_drift_detector (TRAP-32)."""

from __future__ import annotations

import math
import unittest

from freight_bid_feats.toll_drift_detector import TollDriftDetectorService


class TestTollDriftDetector(unittest.TestCase):
    def setUp(self) -> None:
        self.detector = TollDriftDetectorService(eps=1e-8)

    def test_welford_stable_under_large_offset(self) -> None:
        """TRAP-32: 1e5 offset + small perturbation avoids catastrophic cancellation and matches shifted baseline."""
        base = [100000.0 + d for d in (-0.2, -0.1, 0.0, 0.1, 0.2)]
        zero_centered = [-0.2, -0.1, 0.0, 0.1, 0.2]
        sum_big = self.detector.summarize_series(base)
        sum_zero = self.detector.summarize_series(zero_centered)
        self.assertAlmostEqual(sum_big.variance, sum_zero.variance, places=9)
        self.assertAlmostEqual(sum_big.stddev, sum_zero.stddev, places=9)
        norm_big = self.detector.normalize_series(base, sum_big)
        norm_zero = self.detector.normalize_series(zero_centered, sum_zero)
        for a, b in zip(norm_big, norm_zero):
            self.assertAlmostEqual(a, b, places=6)

    def test_constant_zero_variance_guarded_against_div_zero(self) -> None:
        """TRAP-32: constant feature series yields is_constant=True and finite z-scores via eps inside sqrt."""
        const_vals = [1250.0, 1250.0, 1250.0, 1250.0]
        summary = self.detector.summarize_series(const_vals)
        self.assertTrue(summary.is_constant)
        self.assertEqual(summary.status_code, "CONSTANT_SERIES")
        normed = self.detector.normalize_series([1250.0, 1250.0], summary)
        self.assertTrue(all(math.isfinite(x) and x == 0.0 for x in normed))

    def test_empty_series_handled_safely(self) -> None:
        summary = self.detector.summarize_series([None, float("nan"), float("inf")])
        self.assertEqual(summary.count, 0)
        self.assertEqual(summary.status_code, "EMPTY_SERIES")
        normed = self.detector.normalize_series([10.0, None], summary)
        self.assertEqual(normed, (0.0, 0.0))

    def test_psi_nominal_on_matched_distributions(self) -> None:
        baseline = [1.0 + 0.05 * i for i in range(40)]
        current = [1.02 + 0.05 * i for i in range(40)]
        res = self.detector.evaluate_drift("toll_per_km", baseline, current)
        self.assertFalse(res.drift_alert)
        self.assertEqual(res.drift_severity, "NOMINAL")
        self.assertLess(res.psi_score, 0.15)

    def test_psi_critical_on_shifted_distribution(self) -> None:
        baseline = [1.10, 1.15, 1.20, 1.22, 1.18, 1.25, 1.19, 1.21] * 4
        current = [2.40, 2.55, 2.60, 2.75, 2.80, 2.90] * 4
        res = self.detector.evaluate_drift("toll_per_km", baseline, current)
        self.assertTrue(res.drift_alert)
        self.assertEqual(res.drift_severity, "CRITICAL")
        self.assertGreater(res.psi_score, 0.25)

    def test_constant_baseline_detects_outlier_shift(self) -> None:
        res = self.detector.evaluate_drift("axle_fee", [500.0, 500.0, 500.0], [900.0, 900.0])
        self.assertTrue(res.drift_alert)
        self.assertGreater(res.max_abs_zscore, 1000.0)


if __name__ == "__main__":
    unittest.main()
