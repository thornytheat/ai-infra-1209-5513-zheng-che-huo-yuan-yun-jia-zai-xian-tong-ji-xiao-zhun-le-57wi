"""Command-line interface for freight_bid_feats."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from freight_bid_feats import FreightFeatureEngine
from freight_bid_feats.core.freight_store import FreightDomainError, read_json_file
from freight_bid_feats.haul_schema_registry import SchemaPublishRequest


def _default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_config_path() -> Path | None:
    candidate = _default_project_root() / "configs" / "freight_runtime.json"
    return candidate if candidate.is_file() else None


def _run_with_engine(db_path: str | None, callback: Any) -> dict[str, Any]:
    if db_path:
        engine = FreightFeatureEngine(db_path=db_path, config_path=_default_config_path())
        return callback(engine)
    with tempfile.TemporaryDirectory() as tmpdir:
        engine = FreightFeatureEngine(
            db_path=Path(tmpdir) / "freight_runtime.sqlite3",
            config_path=_default_config_path(),
        )
        return callback(engine)


def cmd_demo(args: argparse.Namespace) -> dict[str, Any]:
    sample_file = _default_project_root() / "sample_data" / "normal_bid_requests.json"
    if sample_file.is_file():
        payload = read_json_file(sample_file)
        snapshots = payload.get("requests", [])
    else:
        snapshots = [
            {
                "sample_id": "BID-DEMO-01",
                "lane_code": "SH-SZ-01",
                "province_pair": "SH-GD",
                "request_ts_utc": "2026-06-15T08:30:00Z",
                "schema_version": "v1",
                "distance_km": 1420.0,
                "cargo_tons": 24.0,
                "axle_count": 6,
                "estimated_toll_yuan": 1750.0,
                "historical_events": [
                    {
                        "event_id": "HIST-01",
                        "lane_code": "SH-SZ-01",
                        "event_ts_utc": "2026-06-14T10:00:00Z",
                        "settled_rate_yuan": 6600.0,
                    }
                ],
            }
        ]

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        result = engine.assemble_bid_requests("REQ-DEMO-001", snapshots, pad_to_batch=4)
        drift = engine.evaluate_toll_drift(
            "toll_per_km",
            [1.15, 1.22, 1.18, 1.25, 1.21, 1.19],
            [1.20, 1.24, 1.23, 1.27],
        )
        return {
            "mode": "demo",
            "wal_mode": engine.storage.wal_mode_status(),
            "assembled": result,
            "drift_check": drift.to_dict(),
            "journal_summary": engine.journal.summary().to_dict(),
        }

    return _run_with_engine(args.db_path, _exec)


def cmd_degraded(args: argparse.Namespace) -> dict[str, Any]:
    sample_file = _default_project_root() / "sample_data" / "degraded_corridor_cases.json"
    if sample_file.is_file():
        payload = read_json_file(sample_file)
        snapshots = payload.get("requests", [])
    else:
        snapshots = [
            {
                "sample_id": "BID-OOD-01",
                "lane_code": "NEW-XJ-09",
                "province_pair": "XJ-QH",
                "request_ts_utc": "2026-06-15T08:30:00Z",
                "schema_version": "v1",
                "distance_km": 3200.0,
                "cargo_tons": 32.0,
                "axle_count": 6,
                "estimated_toll_yuan": 24000.0,
                "metadata": {"actual_unload_ts": "2026-06-16T14:00:00Z"},
                "historical_events": [
                    {
                        "event_id": "FUTURE-TRIP-1",
                        "lane_code": "NEW-XJ-09",
                        "event_ts_utc": "2026-06-16T09:00:00Z",
                        "settled_rate_yuan": 18000.0,
                    }
                ],
            },
            {
                "sample_id": "BID-EMPTY-FIELDS",
                "lane_code": "NEW-EMPTY",
                "province_pair": "UNKNOWN",
                "request_ts_utc": "2026-06-15T08:30:00Z",
                "schema_version": "v1",
            },
        ]

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        degraded_res = engine.assemble_bid_requests("REQ-DEGRADED-001", snapshots)
        empty_res = engine.assemble_bid_requests("REQ-EMPTY-BATCH", [])
        const_drift = engine.evaluate_toll_drift(
            "offset_toll",
            [100000.0, 100000.0, 100000.0, 100000.0],
            [100000.0, 100000.0001],
        )
        return {
            "mode": "degraded",
            "degraded_batch": degraded_res,
            "empty_batch": empty_res,
            "constant_offset_drift": const_drift.to_dict(),
        }

    return _run_with_engine(args.db_path, _exec)


def cmd_publish_schema(args: argparse.Namespace) -> dict[str, Any]:
    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        bins = tuple(float(x.strip()) for x in args.bins.split(",") if x.strip())
        req = SchemaPublishRequest(
            edition_id=args.edition_id,
            expected_revision=args.expected_revision,
            valid_from_utc=args.valid_from,
            valid_until_utc=args.valid_until,
            corridor_bins=bins,
            tonnage_scale=args.tonnage_scale,
            toll_multiplier=args.toll_multiplier,
            ood_z_threshold=args.ood_z_threshold,
            allow_overlap_override=args.allow_overlap,
        )
        return engine.publish_schema_edition(req)

    return _run_with_engine(args.db_path, _exec)


def cmd_assemble_frame(args: argparse.Namespace) -> dict[str, Any]:
    payload = read_json_file(args.input_json)
    requests = payload.get("requests", payload if isinstance(payload, list) else [])

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        return engine.assemble_bid_requests(
            request_id=args.request_id,
            raw_snapshots=requests,
            pad_to_batch=args.pad_to,
        )

    return _run_with_engine(args.db_path, _exec)


def cmd_inspect_drift(args: argparse.Namespace) -> dict[str, Any]:
    baseline = [float(x) for x in args.baseline.split(",") if x.strip()]
    current = [float(x) for x in args.current.split(",") if x.strip()]

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        return engine.evaluate_toll_drift(args.feature, baseline, current).to_dict()

    return _run_with_engine(args.db_path, _exec)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="freight_bid_feats", description="Freight bid feature compatibility CLI")
    parser.add_argument("--db-path", default=None, help="Optional SQLite WAL database path")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run standard feature assembly and drift demo")
    p_demo.set_defaults(func=cmd_demo)

    p_deg = sub.add_parser("degraded", help="Run dirty, OOD, leakage, and empty batch degraded demo")
    p_deg.set_defaults(func=cmd_degraded)

    p_pub = sub.add_parser("publish-schema", help="Publish a schema edition with CAS optimistic locking")
    p_pub.add_argument("--edition-id", required=True)
    p_pub.add_argument("--expected-revision", type=int, required=True)
    p_pub.add_argument("--valid-from", required=True)
    p_pub.add_argument("--valid-until", required=True)
    p_pub.add_argument("--bins", default="0,150,450,900,1800,4000")
    p_pub.add_argument("--tonnage-scale", type=float, default=30.0)
    p_pub.add_argument("--toll-multiplier", type=float, default=1.0)
    p_pub.add_argument("--ood-z-threshold", type=float, default=3.2)
    p_pub.add_argument("--allow-overlap", action="store_true")
    p_pub.set_defaults(func=cmd_publish_schema)

    p_asm = sub.add_parser("assemble-frame", help="Assemble a bid feature frame from JSON file")
    p_asm.add_argument("--input-json", required=True)
    p_asm.add_argument("--request-id", default="CLI-ASM-01")
    p_asm.add_argument("--pad-to", type=int, default=None)
    p_asm.set_defaults(func=cmd_assemble_frame)

    p_drf = sub.add_parser("inspect-drift", help="Evaluate Welford z-score and PSI drift")
    p_drf.add_argument("--feature", default="toll_per_km")
    p_drf.add_argument("--baseline", required=True)
    p_drf.add_argument("--current", required=True)
    p_drf.set_defaults(func=cmd_inspect_drift)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        output = args.func(args)
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except FreightDomainError as exc:
        print(json.dumps(exc.as_payload(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
