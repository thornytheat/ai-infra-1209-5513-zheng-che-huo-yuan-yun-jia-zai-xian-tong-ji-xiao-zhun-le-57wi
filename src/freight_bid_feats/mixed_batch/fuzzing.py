"""Deterministic adversarial invariance fuzzing for mixed batches.

For every randomized case the fuzzer:

1. builds a random mixed cohort (lane/cold/OOD/missing/leakage/v1-v2);
2. runs the fast mixed runner in the given order and in a deterministically
   shuffled order, sometimes with dynamic empty-slot padding;
3. computes the canonical solo result for every quote through
   ``FreightFeatureEngine.assemble_bid_requests`` (one quote per batch);
4. compares feature vectors (< 1e-9), masks, config hashes and OOD rejection
   / confidence decisions item by item.

Any mismatch is returned in the report; the CLI turns a non-empty mismatch
list into a failing exit code.
"""

from __future__ import annotations

import random
from typing import Any

from freight_bid_feats.mixed_batch.generator import generate_mixed_requests, shuffled

VECTOR_TOL = 1e-9


def _compare_outcome_to_solo(outcome: Any, solo: dict[str, Any], case_id: str, sample_id: str) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    solo_row = solo["frame"]["rows"][0]
    solo_fb = solo["fallback_reports"][0]
    if outcome.config_hash != solo["frame"]["config_hash"]:
        problems.append(
            {
                "case": case_id,
                "sample_id": sample_id,
                "field": "config_hash",
                "mixed": outcome.config_hash,
                "solo": solo["frame"]["config_hash"],
            }
        )
    if list(outcome.validity_mask) != list(solo_row["validity_mask"]):
        problems.append(
            {
                "case": case_id,
                "sample_id": sample_id,
                "field": "validity_mask",
                "mixed": list(outcome.validity_mask),
                "solo": list(solo_row["validity_mask"]),
            }
        )
    for idx, (mv, sv) in enumerate(zip(outcome.feature_vector, solo_row["feature_vector"])):
        if abs(float(mv) - float(sv)) > VECTOR_TOL:
            problems.append(
                {
                    "case": case_id,
                    "sample_id": sample_id,
                    "field": f"feature_vector[{idx}]",
                    "mixed": mv,
                    "solo": sv,
                    "delta": abs(float(mv) - float(sv)),
                }
            )
    if bool(outcome.ood_rejected) != bool(solo_fb["ood_rejected"]):
        problems.append(
            {
                "case": case_id,
                "sample_id": sample_id,
                "field": "ood_rejected",
                "mixed": outcome.ood_rejected,
                "solo": solo_fb["ood_rejected"],
            }
        )
    if abs(float(outcome.calibrated_confidence) - float(solo_fb["calibrated_confidence"])) > VECTOR_TOL:
        problems.append(
            {
                "case": case_id,
                "sample_id": sample_id,
                "field": "calibrated_confidence",
                "mixed": outcome.calibrated_confidence,
                "solo": solo_fb["calibrated_confidence"],
            }
        )
    if outcome.fallback_reason != solo_fb["fallback_reason"]:
        problems.append(
            {
                "case": case_id,
                "sample_id": sample_id,
                "field": "fallback_reason",
                "mixed": outcome.fallback_reason,
                "solo": solo_fb["fallback_reason"],
            }
        )
    return problems


def run_invariance_fuzz(
    engine: Any,
    cases: int = 32,
    seed: int = 2611,
    max_batch: int = 12,
    persist_journal: bool = False,
) -> dict[str, Any]:
    """Run the fuzz suite against an initialized engine and return a report dict."""
    rng = random.Random(seed)
    mismatches: list[dict[str, Any]] = []
    checked_items = 0
    checked_shuffle_pairs = 0
    max_vector_delta = 0.0
    pad_modes: list[Any] = []

    for case_idx in range(max(1, int(cases))):
        case_id = f"FUZZ-C{case_idx:03d}"
        k = rng.randint(1, max(1, int(max_batch)))
        case_seed = seed * 1009 + case_idx * 37 + 11
        batch = generate_mixed_requests(k, seed=case_seed, prefix=f"F{case_idx:03d}")
        pad_choice = rng.choice([None, None, k, 8, 16, 24, 32])
        if pad_choice is not None and pad_choice < k:
            pad_choice = None
        pad_modes.append(pad_choice)

        ordered = engine.mixed_batch.run_mixed_batch(
            f"{case_id}-ORDER",
            batch,
            pad_to_batch=pad_choice,
            persist_journal=persist_journal,
        )
        shuffled_batch = shuffled(batch, seed=case_seed + 7)
        shuffled_report = engine.mixed_batch.run_mixed_batch(
            f"{case_id}-SHUFFLE",
            shuffled_batch,
            pad_to_batch=pad_choice,
            persist_journal=persist_journal,
        )
        ordered_by_id = ordered.outcome_by_sample()
        shuffled_by_id = shuffled_report.outcome_by_sample()

        for j, snap in enumerate(batch):
            sid = str(snap["sample_id"])
            checked_items += 1
            solo = engine.assemble_bid_requests(f"{case_id}-SOLO-{j}", [snap])
            outcome = ordered_by_id.get(sid)
            if outcome is None:
                mismatches.append(
                    {"case": case_id, "sample_id": sid, "field": "missing_outcome_in_mixed"}
                )
                continue
            for idx, (mv, sv) in enumerate(
                zip(outcome.feature_vector, solo["frame"]["rows"][0]["feature_vector"])
            ):
                max_vector_delta = max(max_vector_delta, abs(float(mv) - float(sv)))
            mismatches.extend(_compare_outcome_to_solo(outcome, solo, case_id, sid))

            shuf_outcome = shuffled_by_id.get(sid)
            if shuf_outcome is None:
                mismatches.append(
                    {"case": case_id, "sample_id": sid, "field": "missing_outcome_in_shuffled"}
                )
                continue
            checked_shuffle_pairs += 1
            if list(shuf_outcome.feature_vector) != list(outcome.feature_vector):
                mismatches.append(
                    {
                        "case": case_id,
                        "sample_id": sid,
                        "field": "shuffled_feature_vector",
                        "ordered": list(outcome.feature_vector),
                        "shuffled": list(shuf_outcome.feature_vector),
                    }
                )
            if bool(shuf_outcome.ood_rejected) != bool(outcome.ood_rejected):
                mismatches.append(
                    {
                        "case": case_id,
                        "sample_id": sid,
                        "field": "shuffled_ood_rejected",
                        "ordered": outcome.ood_rejected,
                        "shuffled": shuf_outcome.ood_rejected,
                    }
                )

    return {
        "suite": "mixed_batch_invariance_fuzz",
        "seed": seed,
        "cases": int(cases),
        "checked_items": checked_items,
        "checked_shuffle_pairs": checked_shuffle_pairs,
        "max_vector_delta": max_vector_delta,
        "pad_modes": [None if p is None else int(p) for p in pad_modes],
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:50],
        "passed": not mismatches,
    }
