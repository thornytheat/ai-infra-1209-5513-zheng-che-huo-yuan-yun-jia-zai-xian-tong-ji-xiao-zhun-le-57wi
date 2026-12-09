"""End-to-end integration tests for freight_bid_feats pipeline, WAL propagation, CLI, and HTTP API."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from freight_bid_feats import FreightFeatureEngine
from freight_bid_feats.haul_schema_registry import SchemaPublishRequest
from freight_bid_feats.server import create_server


class TestEndToEndFreightBidFeats(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "e2e.sqlite3"
        self.snap_path = Path(self.tmp.name) / "schema_snap.json"
        self.root_dir = Path(__file__).resolve().parents[1]
        self.cfg_path = self.root_dir / "configs" / "freight_runtime.json"
        self.engine = FreightFeatureEngine(
            db_path=self.db_path,
            config_path=self.cfg_path,
            snapshot_path=self.snap_path,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_full_pipeline_normal_and_cold_lane(self) -> None:
        samples = [
            {
                "sample_id": "E2E-1",
                "lane_code": "SH-SZ-01",
                "province_pair": "SH-GD",
                "request_ts_utc": "2026-06-15T08:00:00Z",
                "schema_version": "v1",
                "distance_km": 1400.0,
                "cargo_tons": 25.0,
                "axle_count": 6,
                "estimated_toll_yuan": 1750.0,
            },
            {
                "sample_id": "E2E-2",
                "lane_code": "NEW-SH-HZ-88",
                "province_pair": "SH-GD",
                "request_ts_utc": "2026-06-15T08:00:00Z",
                "schema_version": "v2",
                "distance_km": 500.0,
                "cargo_tons": 18.0,
                "axle_count": 4,
                "estimated_toll_yuan": 590.0,
            },
        ]
        out = self.engine.assemble_bid_requests("REQ-E2E-1", samples, pad_to_batch=4)
        self.assertEqual(out["frame"]["status_code"], "VALID_FRAME")
        self.assertEqual(out["frame"]["valid_sample_count"], 2)
        self.assertEqual(out["frame"]["padded_slot_count"], 2)
        self.assertEqual(out["fallback_reports"][0]["resolved_scope"], "lane")
        self.assertEqual(out["fallback_reports"][1]["resolved_scope"], "province_pair")

    def test_schema_publish_propagates_config_hash_across_three_modules(self) -> None:
        """Verify SQLite WAL schema update invalidates bridge, fallback, and assembler caches and updates journal."""
        req_snap = [
            {
                "sample_id": "PROP-1",
                "lane_code": "SH-SZ-01",
                "province_pair": "SH-GD",
                "request_ts_utc": "2026-06-15T08:00:00Z",
                "schema_version": "v1",
                "distance_km": 600.0,
                "cargo_tons": 24.0,
                "axle_count": 6,
                "estimated_toll_yuan": 720.0,
            }
        ]
        first = self.engine.assemble_bid_requests("PROP-R1", req_snap)
        hash_v1 = first["frame"]["config_hash"]

        pub = self.engine.publish_schema_edition(
            SchemaPublishRequest(
                edition_id="freight_schema_v3_holiday",
                expected_revision=1,
                valid_from_utc="2027-01-01T00:00:00Z",
                valid_until_utc="2028-01-01T00:00:00Z",
                corridor_bins=(0.0, 200.0, 500.0, 1000.0, 3000.0),
                tonnage_scale=32.0,
                toll_multiplier=1.25,
                ood_z_threshold=2.8,
            )
        )
        hash_v2 = pub["config_hash"]
        self.assertNotEqual(hash_v1, hash_v2)

        second = self.engine.assemble_bid_requests("PROP-R2", req_snap)
        self.assertEqual(second["frame"]["config_hash"], hash_v2)
        self.assertNotEqual(first["frame"]["frame_digest"], second["frame"]["frame_digest"])
        self.assertGreaterEqual(self.engine.bridge.cache_stats()["invalidation_count"], 2)
        self.assertGreaterEqual(self.engine.fallback.cache_stats()["invalidation_count"], 2)
        self.assertGreaterEqual(self.engine.assembler.cache_stats()["invalidation_count"], 2)

        summary = self.engine.journal.summary()
        self.assertEqual(summary.distinct_config_hashes, tuple(sorted([hash_v1, hash_v2])))

    def test_cli_demo_returns_valid_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "freight_bid_feats.cli", "demo"],
            cwd=str(self.root_dir),
            env={"PYTHONPATH": str(self.root_dir / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(payload["wal_mode"], "wal")
        self.assertEqual(payload["assembled"]["frame"]["status_code"], "VALID_FRAME")

    def test_cli_degraded_handles_leakage_ood_and_empty_batch(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "freight_bid_feats.cli", "degraded"],
            cwd=str(self.root_dir),
            env={"PYTHONPATH": str(self.root_dir / "src")},
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "degraded")
        self.assertEqual(payload["empty_batch"]["frame"]["status_code"], "EMPTY_BATCH")
        self.assertGreaterEqual(payload["degraded_batch"]["frame"]["leakage_rejected_count"], 1)

    def test_live_http_server_get_and_post_endpoints(self) -> None:
        daemon = create_server(host="127.0.0.1", port=0, db_path=self.db_path, config_path=self.cfg_path)
        port = daemon.server_address[1]
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["wal_mode"], "wal")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 8)

            req_body = json.dumps(
                {
                    "request_id": "HTTP-E2E",
                    "requests": [
                        {
                            "sample_id": "HTTP-S1",
                            "lane_code": "SH-SZ-01",
                            "province_pair": "SH-GD",
                            "request_ts_utc": "2026-06-15T08:00:00Z",
                            "distance_km": 900.0,
                            "cargo_tons": 25.0,
                            "axle_count": 6,
                            "estimated_toll_yuan": 1100.0,
                        }
                    ],
                }
            ).encode("utf-8")
            post_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/features/assemble",
                data=req_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(post_req, timeout=3) as resp:
                assembled = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(assembled["frame"]["status_code"], "VALID_FRAME")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/journal/records", timeout=3) as resp:
                journal = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(journal["summary"]["total_frames"], 1)
        finally:
            daemon.shutdown()
            daemon.server_close()
            thread.join(timeout=2)

    def test_http_server_rejects_stale_cas_publish_with_409(self) -> None:
        daemon = create_server(host="127.0.0.1", port=0, db_path=self.db_path, config_path=self.cfg_path)
        port = daemon.server_address[1]
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            bad_body = json.dumps(
                {
                    "edition_id": "stale_v9",
                    "expected_revision": 0,
                    "valid_from_utc": "2027-01-01T00:00:00Z",
                    "valid_until_utc": "2028-01-01T00:00:00Z",
                    "corridor_bins": [0.0, 300.0, 1000.0],
                    "tonnage_scale": 30.0,
                    "toll_multiplier": 1.0,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/schemas/publish",
                data=bad_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            daemon.shutdown()
            daemon.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
