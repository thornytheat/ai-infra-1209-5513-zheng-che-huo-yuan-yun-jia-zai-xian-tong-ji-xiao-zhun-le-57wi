"""Command-line interface for freight_bid_feats."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from freight_bid_feats import FreightFeatureEngine
from freight_bid_feats.core.freight_store import FreightDomainError, read_json_file
from freight_bid_feats.haul_schema_registry import SchemaPublishRequest
from freight_bid_feats.mixed_batch.benchmark import (
    measure_mode,
    run_inprocess_benchmark,
    run_isolated_benchmark,
)
from freight_bid_feats.mixed_batch.fault_replay import run_fault_replay
from freight_bid_feats.mixed_batch.fuzzing import run_invariance_fuzz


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


def cmd_mixed_batch(args: argparse.Namespace) -> dict[str, Any]:
    payload = read_json_file(args.input_json)
    requests = payload.get("requests", payload if isinstance(payload, list) else [])

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        return engine.run_mixed_batch(
            request_id=args.request_id,
            raw_snapshots=requests,
            pad_to_batch=args.pad_to,
            chunk_size=args.chunk_size,
            persist_journal=not args.no_journal,
        )

    return _run_with_engine(args.db_path, _exec)


def cmd_inspect_drift(args: argparse.Namespace) -> dict[str, Any]:
    baseline = [float(x) for x in args.baseline.split(",") if x.strip()]
    current = [float(x) for x in args.current.split(",") if x.strip()]

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        return engine.evaluate_toll_drift(args.feature, baseline, current).to_dict()

    return _run_with_engine(args.db_path, _exec)


def cmd_bench(args: argparse.Namespace) -> dict[str, Any]:
    # Hidden worker mode: one isolated measurement for a single mode.
    if getattr(args, "bench_worker", False):
        return measure_mode(args.mode, n=args.n, seed=args.seed)

    if args.in_process:
        report = run_inprocess_benchmark(
            n=args.n,
            seed=args.seed,
            include_solo=args.with_solo,
            speedup_target=args.speedup_target,
            memory_tolerance=args.memory_tolerance,
        )
    else:
        report = run_isolated_benchmark(
            n=args.n,
            seed=args.seed,
            include_solo=args.with_solo,
            speedup_target=args.speedup_target,
            memory_tolerance=args.memory_tolerance,
            repeats=args.repeats,
        )
    if args.require_targets and not report["targets"]["targets_met"]:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        targets = report["targets"]
        raise FreightDomainError(
            "BENCH_TARGET_NOT_MET",
            f"Benchmark targets not met: speedup={targets.get('speedup')} "
            f"(>= {targets.get('speedup_target')}), memory_ok="
            f"{targets.get('peak_memory_not_exceeded', targets.get('memory_not_exceeded'))}",
            {"targets": targets},
        )
    return report


def cmd_fuzz(args: argparse.Namespace) -> dict[str, Any]:
    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        report = run_invariance_fuzz(engine, cases=args.cases, seed=args.seed)
        if not report["passed"]:
            raise FreightDomainError(
                "FUZZ_INVARIANCE_MISMATCH",
                f"{report['mismatch_count']} batch/solo invariance mismatches across "
                f"{report['checked_items']} items",
                {
                    "mismatch_count": report["mismatch_count"],
                    "checked_items": report["checked_items"],
                    "mismatches": report["mismatches"][:10],
                },
            )
        return report

    return _run_with_engine(args.db_path, _exec)


def cmd_fault_replay(args: argparse.Namespace) -> dict[str, Any]:
    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        report = run_fault_replay(
            engine, quotes=args.quotes, workers=args.workers, seed=args.seed
        )
        if not report["passed"]:
            raise FreightDomainError(
                "FAULT_REPLAY_VIOLATION",
                "Concurrent switch fault replay violated version pinning/audit invariants",
                {
                    "worker_errors": report["worker_errors"][:5],
                    "audit_clean": report["version_audit"]["clean"],
                    "quote_violations": len(report["version_audit"]["quote_violations"]),
                    "journal_violations": len(report["version_audit"]["journal_violations"]),
                    "equiv_mismatches": report["equivalence_mismatches"][:5],
                },
            )
        return report

    return _run_with_engine(args.db_path, _exec)


def cmd_quote_submit(args: argparse.Namespace) -> dict[str, Any]:
    payload = read_json_file(args.input_json)
    if isinstance(payload, dict) and isinstance(payload.get("basis"), dict):
        basis = payload["basis"]
        quote_id = args.quote_id or payload.get("quote_id")
    else:
        basis = payload
        quote_id = args.quote_id
    if not isinstance(basis, dict):
        raise FreightDomainError("INVALID_QUOTE_BASIS", "Quote input JSON must be an object")

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        return engine.submit_quote(basis, quote_id=str(quote_id) if quote_id else None)

    return _run_with_engine(args.db_path, _exec)


def cmd_quote_retry(args: argparse.Namespace) -> dict[str, Any]:
    if args.correction_json:
        correction = read_json_file(args.correction_json)
    else:
        try:
            correction = json.loads(args.correction or "{}")
        except json.JSONDecodeError as exc:
            raise FreightDomainError("INVALID_CORRECTION", f"--correction must be JSON: {exc}") from exc
    if not isinstance(correction, dict):
        raise FreightDomainError("INVALID_CORRECTION", "Correction must be a JSON object")

    def _exec(engine: FreightFeatureEngine) -> dict[str, Any]:
        return engine.correct_and_retry_quote(args.quote_id, correction)

    return _run_with_engine(args.db_path, _exec)


def cmd_run(args: argparse.Namespace) -> dict[str, Any] | None:
    from freight_bid_feats.server import create_server

    cfg_path = args.config or (
        str(_default_config_path()) if _default_config_path() is not None else None
    )
    daemon = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db_path or None,
        config_path=cfg_path,
    )
    print(
        json.dumps(
            {
                "mode": "run",
                "host": args.host,
                "port": daemon.server_address[1],
                "db_path": str(daemon.engine.storage.db_path),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        daemon.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        daemon.shutdown()
        daemon.server_close()
    return None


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

    p_mix = sub.add_parser("mixed-batch", help="Run the batch-invariant high-throughput mixed runner from JSON")
    p_mix.add_argument("--input-json", required=True)
    p_mix.add_argument("--request-id", default="CLI-MIX-01")
    p_mix.add_argument("--pad-to", type=int, default=None)
    p_mix.add_argument("--chunk-size", type=int, default=256)
    p_mix.add_argument("--no-journal", action="store_true")
    p_mix.set_defaults(func=cmd_mixed_batch)

    p_qsub = sub.add_parser("quote-submit", help="Accept and process one quote (edition pinned at acceptance)")
    p_qsub.add_argument("--input-json", required=True, help="Quote basis JSON, or {quote_id, basis}")
    p_qsub.add_argument("--quote-id", default=None)
    p_qsub.set_defaults(func=cmd_quote_submit)

    p_qretry = sub.add_parser("quote-retry", help="Apply a late basis correction and synchronously retry")
    p_qretry.add_argument("--quote-id", required=True)
    p_qretry.add_argument("--correction-json", default=None, help="JSON file with corrected fields/patch")
    p_qretry.add_argument("--correction", default=None, help="Inline correction JSON object")
    p_qretry.set_defaults(func=cmd_quote_retry)

    p_drf = sub.add_parser("inspect-drift", help="Evaluate Welford z-score and PSI drift")
    p_drf.add_argument("--feature", default="toll_per_km")
    p_drf.add_argument("--baseline", required=True)
    p_drf.add_argument("--current", required=True)
    p_drf.set_defaults(func=cmd_inspect_drift)

    p_bench = sub.add_parser("bench", help="Benchmark 10k mixed-batch throughput and peak memory vs baseline")
    p_bench.add_argument("--n", type=int, default=10_000)
    p_bench.add_argument("--seed", type=int, default=2611)
    p_bench.add_argument("--in-process", action="store_true", help="Measure in one process instead of isolated workers")
    p_bench.add_argument("--with-solo", action="store_true", help="Also time the literal one-quote solo loop")
    p_bench.add_argument("--speedup-target", type=float, default=1.2)
    p_bench.add_argument("--memory-tolerance", type=float, default=0.0)
    p_bench.add_argument("--repeats", type=int, default=3, help="Best-of-N cold runs per mode (default 3)")
    p_bench.add_argument("--require-targets", action="store_true", help="Exit code 2 when performance gates fail")
    p_bench.add_argument("--bench-worker", action="store_true", help=argparse.SUPPRESS)
    p_bench.add_argument("--mode", choices=["engine_mixed", "runner_mixed", "solo_loop"], default="runner_mixed")
    p_bench.set_defaults(func=cmd_bench)

    p_fuzz = sub.add_parser("fuzz", help="Randomized order/padding invariance fuzz against solo calculation")
    p_fuzz.add_argument("--cases", type=int, default=24)
    p_fuzz.add_argument("--seed", type=int, default=2611)
    p_fuzz.set_defaults(func=cmd_fuzz)

    p_replay = sub.add_parser("fault-replay", help="Replay concurrent schema switch failure/rollback with live intake")
    p_replay.add_argument("--quotes", type=int, default=160)
    p_replay.add_argument("--workers", type=int, default=8)
    p_replay.add_argument("--seed", type=int, default=2611)
    p_replay.set_defaults(func=cmd_fault_replay)

    p_run = sub.add_parser("run", help="Start the HTTP service (same runtime as python -m freight_bid_feats.server)")
    p_run.add_argument("--host", default="0.0.0.0")
    p_run.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    p_run.add_argument("--db-path", default=None)
    p_run.add_argument("--config", default=None)
    p_run.set_defaults(func=cmd_run)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        output = args.func(args)
    except FreightDomainError as exc:
        print(json.dumps(exc.as_payload(), indent=2, ensure_ascii=False), file=sys.stderr)
        return 2
    if output is not None:
        print(json.dumps(output, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
