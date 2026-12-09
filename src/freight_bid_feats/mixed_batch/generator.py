"""Deterministic generator for peak-season mixed bid batches.

The generator mixes lane-matched, cold-province, global-cold, OOD-rejected,
all-missing and leakage-bearing quotes so that batch invariance and the
throughput/memory bench exercise every downstream branch.
"""

from __future__ import annotations

import random
from typing import Any, Sequence

LANE_PROVINCE: dict[str, str] = {
    "SH-SZ-01": "SH-GD",
    "NEW-SH-GZ-09": "SH-GD",
    "BJ-TJ-02": "BJ-TJ",
    "GZ-SC-07": "GD-SC",
    "XM-WH-11": "FJ-HB",
    "CD-XA-05": "SC-SX",
    "WH-NJ-03": "HB-JS",
    "QD-LY-08": "SD-JS",
    "COLD-XJ-03": "XJ-QH",
    "COLD-NM-08": "NM-SX",
}

# Lanes that have seeded lane priors in configs/freight_runtime.json.
PRIOR_LANES = ("SH-SZ-01",)
PRIOR_PROVINCES = ("SH-GD", "BJ-TJ")


def generate_mixed_requests(
    n: int = 10_000,
    seed: int = 2611,
    *,
    prefix: str = "MIX",
    ood_ratio: float = 0.06,
    missing_ratio: float = 0.05,
    leakage_ratio: float = 0.35,
) -> list[dict[str, Any]]:
    """Generate ``n`` deterministic mixed raw snapshot dicts."""
    if n < 0:
        raise ValueError("n must be non-negative")
    rng = random.Random(seed)
    lanes = tuple(LANE_PROVINCE.keys())
    requests: list[dict[str, Any]] = []
    for i in range(n):
        kind_roll = rng.random()
        if kind_roll < missing_ratio:
            requests.append(_missing_case(prefix, seed, i, rng))
            continue
        if kind_roll < missing_ratio + ood_ratio:
            requests.append(_ood_case(prefix, seed, i, rng, leakage_ratio))
            continue
        lane = lanes[(i * 7 + seed) % len(lanes)]
        province = LANE_PROVINCE[lane]
        distance = float(120 + (i * 137 % 3800) + (i % 13))
        tons = float(12 + (i * 3 % 22) + (i % 5) * 0.5)
        axles = (2, 4, 5, 6)[i % 4]
        toll_per_km = 0.95 + (i % 9) * 0.07 + rng.uniform(-0.05, 0.05)
        toll = round(distance * max(toll_per_km, 0.2), 1)
        hour = i % 24
        minute = (i * 7) % 60
        req: dict[str, Any] = {
            "sample_id": f"{prefix}-{seed}-{i:06d}",
            "lane_code": lane,
            "province_pair": province,
            "request_ts_utc": f"2026-06-15T{hour:02d}:{minute:02d}:00Z",
            "schema_version": "v1" if i % 2 == 0 else "v2",
            "distance_km": distance,
            "cargo_tons": tons,
            "axle_count": axles,
            "estimated_toll_yuan": toll,
        }
        if rng.random() < leakage_ratio:
            req["historical_events"] = [
                {
                    "event_id": f"H-{seed}-{i}-a",
                    "lane_code": lane,
                    "event_ts_utc": "2026-06-10T10:00:00Z",
                    "settled_rate_yuan": round(4800.0 + (i % 500) * 3.0 + rng.uniform(-40, 40), 2),
                },
                {
                    "event_id": f"H-{seed}-{i}-b",
                    "lane_code": lane,
                    "event_ts_utc": "2026-06-12T10:00:00Z",
                    "settled_rate_yuan": round(5200.0 + (i % 400) * 2.0 + rng.uniform(-40, 40), 2),
                },
            ]
            if i % 11 == 0:
                # A future event that must be rejected by the leakage shield.
                req["historical_events"].append(
                    {
                        "event_id": f"FUT-{seed}-{i}",
                        "lane_code": lane,
                        "event_ts_utc": "2026-06-16T09:00:00Z",
                        "settled_rate_yuan": 99000.0,
                    }
                )
        requests.append(req)
    return requests


def _missing_case(prefix: str, seed: int, i: int, rng: random.Random) -> dict[str, Any]:
    lane = rng.choice(("COLD-NM-08", "NEW-EMPTY", "UNKNOWN-LANE"))
    return {
        "sample_id": f"{prefix}-{seed}-MISS-{i:06d}",
        "lane_code": lane,
        "province_pair": "NM-SX" if lane == "COLD-NM-08" else "UNKNOWN",
        "request_ts_utc": f"2026-06-15T{(i % 24):02d}:00:00Z",
        "schema_version": "v1",
        "distance_km": None if i % 3 else "",
        "cargo_tons": "N/A" if i % 3 == 1 else None,
        "axle_count": None,
        "estimated_toll_yuan": None,
    }


def _ood_case(prefix: str, seed: int, i: int, rng: random.Random, leakage_ratio: float) -> dict[str, Any]:
    lane = "COLD-XJ-03" if i % 2 else "NEW-XJ-09"
    distance = float(rng.choice((2800.0, 3200.0, 3600.0)))
    toll = round(distance * rng.uniform(6.5, 8.5), 1)
    req: dict[str, Any] = {
        "sample_id": f"{prefix}-{seed}-OOD-{i:06d}",
        "lane_code": lane,
        "province_pair": "XJ-QH",
        "request_ts_utc": "2026-06-15T08:30:00Z",
        "schema_version": "v1",
        "distance_km": distance,
        "cargo_tons": 32.0,
        "axle_count": 6,
        "estimated_toll_yuan": toll,
        "metadata": {"actual_unload_ts": "2026-06-17T10:00:00Z"},
        "historical_events": [
            {
                "event_id": f"TRIP-PAST-{seed}-{i}",
                "lane_code": lane,
                "event_ts_utc": "2026-06-10T09:00:00Z",
                "settled_rate_yuan": 11900.0,
            },
            {
                "event_id": f"TRIP-FUT-{seed}-{i}",
                "lane_code": lane,
                "event_ts_utc": "2026-06-16T09:00:00Z",
                "settled_rate_yuan": 19500.0,
            },
        ],
    }
    return req


def shuffled(
    requests: Sequence[dict[str, Any]], seed: int | None = None
) -> list[dict[str, Any]]:
    """Return a deterministically shuffled copy (does not mutate the input)."""
    out = list(requests)
    random.Random(seed if seed is not None else id(requests) % (2**31)).shuffle(out)
    return out
