"""Compatibility shim for the peak-season mixed-batch runtime.

The canonical implementation lives in :mod:`freight_bid_feats.mixed_batch`;
this module re-exports the public surface under the shorter ``batch_runtime``
name used by operational tooling and verification scripts.
"""

from __future__ import annotations

from freight_bid_feats.mixed_batch.contracts import MixedBatchReport, QuoteOutcome
from freight_bid_feats.mixed_batch.fault_replay import run_fault_replay
from freight_bid_feats.mixed_batch.fuzzing import run_invariance_fuzz
from freight_bid_feats.mixed_batch.generator import generate_mixed_requests, shuffled
from freight_bid_feats.mixed_batch.runner import MixedBatchRunner

# Descriptive aliases.
MixedBatchProcessor = MixedBatchRunner
BatchRunner = MixedBatchRunner

__all__ = [
    "MixedBatchRunner",
    "MixedBatchProcessor",
    "BatchRunner",
    "MixedBatchReport",
    "QuoteOutcome",
    "generate_mixed_requests",
    "shuffled",
    "run_invariance_fuzz",
    "run_fault_replay",
]
