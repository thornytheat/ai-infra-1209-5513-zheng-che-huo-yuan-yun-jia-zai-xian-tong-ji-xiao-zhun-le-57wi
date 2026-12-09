"""Peak-season incident regression tests.

Covers the task contract:

* mixed batches (shuffled order / padded empty slots) are item-wise identical
  to solo calculation for BOTH features and OOD rejection;
* caches are bounded so memory no longer grows with every unique quote;
* late-arriving quotes with corrected basis retry and synchronously update
  cold-start resolution and final features (with lineage);
* concurrent schema switch failure / rollback never leaves an aborted version
  in newly accepted quotes or journal rows; in-flight quotes finish under the
  edition pinned at acceptance;
* 10k mixed-batch throughput improves >= 20% with peak RSS not exceeding the
  baseline implementation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from freight_bid_feats import FreightFeatureEngine
from freight_bid_feats.core.bounded_cache import BoundedLRUCache
from freight_bid_feats.core.freight_store import FreightDomainError
from freight_bid_feats.cold_lane_fallback.contracts import HierarchicalLanePrior
from freight_bid_feats.haul_schema_registry import (
    FeatureSchemaEdition,
    SchemaPublishRequest,
    SchemaWindow,
)
from freight_bid_feats.mixed_batch.benchmark import run_isolated_benchmark
from freight_bid_feats.mixed_batch.fault_replay import run_fault_replay
from freight_bid_feats.mixed_batch.fuzzing import run_invariance_fuzz
from freight_bid_feats.server import create_server

ROOT_DIR = Path(__file__).resolve().parents[1]
CFG_PATH = ROOT_DIR / "configs" / "freight_runtime.json"


def _base_quote(**overrides: object) -> dict:
    quote = {
        "sample_id": "T-LATE-1",
        "lane_code": "COLD-XJ-03",
        "province_pair": "XJ-QH",
        "request_ts_utc": "2026-06-15T08:30:00Z",
        "schema_version": "v1",
        "distance_km": 2800.0,
        "cargo_tons": 32.0,
        "axle_count": 6,
        "estimated_toll_yuan": 24000.0,
        "historical_events": [
            {"event_id": "P1", "lane_code": "COLD-XJ-03", "event_ts_utc": "2026-06-10T09:00:00Z",
             "settled_rate_yuan": 11900.0}
        ],
    }
    quote.update(overrides)  # type: ignore[arg-type]
    return quote


class PeakSeasonRuntimeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "peak.sqlite3"
        self.engine = FreightFeatureEngine(db_path=self.db_path, config_path=CFG_PATH)

    def tearDown(self) -> None:
        self.tmp.cleanup()


class TestMixedBatchInvariance(PeakSeasonRuntimeTestCase):
    def test_mixed_batch_features_and_rejection_match_solo(self) -> None:
        from freight_bid_feats.mixed_batch.generator import generate_mixed_requests

        requests = generate_mixed_requests(24, seed=2611, prefix="INV")
        report = self.engine.run_mixed_batch("INV-MIX", requests)
        by_id = {o["sample_id"]: o for o in report["outcomes"] if not o["is_padding"]}
        self.assertEqual(len(by_id), 24)
        for snap in requests:
            solo = self.engine.assemble_bid_requests(f"SOLO-{snap['sample_id']}", [snap])
            mixed = by_id[str(snap["sample_id"])]
            solo_row = solo["frame"]["rows"][0]
            solo_fb = solo["fallback_reports"][0]
            self.assertEqual(mixed["config_hash"], solo["frame"]["config_hash"])
            self.assertEqual(mixed["validity_mask"], solo_row["validity_mask"])
            for mv, sv in zip(mixed["feature_vector"], solo_row["feature_vector"]):
                self.assertLess(abs(mv - sv), 1e-9)
            self.assertEqual(mixed["ood_rejected"], solo_fb["ood_rejected"])
            self.assertEqual(mixed["fallback_reason"], solo_fb["fallback_reason"])
            self.assertLess(
                abs(mixed["calibrated_confidence"] - solo_fb["calibrated_confidence"]), 1e-9
            )

    def test_shuffled_order_and_padding_preserve_each_quote(self) -> None:
        from freight_bid_feats.mixed_batch.generator import generate_mixed_requests, shuffled

        requests = generate_mixed_requests(12, seed=42, prefix="SHUF")
        ordered = self.engine.mixed_batch.run_mixed_batch("SHUF-O", requests, pad_to_batch=16)
        shuffled_report = self.engine.mixed_batch.run_mixed_batch(
            "SHUF-S", shuffled(requests, seed=7), pad_to_batch=16
        )
        ordered_by_id = ordered.outcome_by_sample()
        shuffled_by_id = shuffled_report.outcome_by_sample()
        self.assertEqual(ordered.padding_count, 4)
        self.assertEqual(shuffled_report.padding_count, 4)
        for sid, outcome in ordered_by_id.items():
            shuf = shuffled_by_id[sid]
            self.assertEqual(list(shuf.feature_vector), list(outcome.feature_vector))
            self.assertEqual(shuf.ood_rejected, outcome.ood_rejected)
            self.assertEqual(list(shuf.validity_mask), list(outcome.validity_mask))
        # Padding slots are all-zero with all-zero mask.
        for outcome in ordered.outcomes:
            if outcome.is_padding:
                self.assertEqual(outcome.feature_vector, (0.0,) * 6)
                self.assertEqual(outcome.validity_mask, (0,) * 6)
        # The fast runner's padded digest equals the canonical engine padded digest.
        canonical = self.engine.assemble_bid_requests(
            "SHUF-CANON", requests, pad_to_batch=16
        )
        self.assertEqual(ordered.frame_digest, canonical["frame"]["frame_digest"])

    def test_fuzz_suite_reports_zero_mismatches(self) -> None:
        report = run_invariance_fuzz(self.engine, cases=10, seed=2611)
        self.assertTrue(report["passed"], msg=json.dumps(report["mismatches"], ensure_ascii=False))
        self.assertGreater(report["checked_items"], 50)
        self.assertEqual(report["mismatch_count"], 0)
        self.assertEqual(report["max_vector_delta"], 0.0)

    def test_bounded_lru_cache_evicts_and_keeps_memory_bounded(self) -> None:
        cache = BoundedLRUCache(max_entries=32, name="unit")
        for i in range(200):
            cache[f"k-{i}"] = i
        self.assertLessEqual(len(cache), 32)
        self.assertGreater(cache.evictions, 0)
        self.assertIsNone(cache.get("k-0"))
        self.assertEqual(cache.get("k-199"), 199)
        cache.clear()
        self.assertEqual(len(cache), 0)

    def test_long_running_unique_batches_do_not_grow_caches_unbounded(self) -> None:
        old_env = os.environ.get("FREIGHT_CACHE_MAX_ENTRIES")
        os.environ["FREIGHT_CACHE_MAX_ENTRIES"] = "64"
        try:
            engine = FreightFeatureEngine(
                db_path=Path(self.tmp.name) / "bounded.sqlite3", config_path=CFG_PATH
            )
            try:
                from freight_bid_feats.mixed_batch.generator import generate_mixed_requests

                for batch_idx in range(3):
                    reqs = generate_mixed_requests(
                        1500, seed=100 + batch_idx, prefix=f"GROW{batch_idx}"
                    )
                    engine.assemble_bid_requests(f"GROW-{batch_idx}", reqs)
                self.assertLessEqual(engine.bridge.cache_stats()["cache_entries"], 64)
                self.assertLessEqual(engine.assembler.cache_stats()["row_cache_entries"], 64)
                self.assertGreater(engine.bridge.cache_stats()["cache_evictions"], 0)
                self.assertGreater(engine.assembler.cache_stats()["cache_evictions"], 0)
            finally:
                pass
        finally:
            if old_env is None:
                os.environ.pop("FREIGHT_CACHE_MAX_ENTRIES", None)
            else:
                os.environ["FREIGHT_CACHE_MAX_ENTRIES"] = old_env


class TestLateQuoteCorrectionRetry(PeakSeasonRuntimeTestCase):
    def test_correction_retry_synchronously_updates_cold_start_and_features(self) -> None:
        first = self.engine.submit_quote(_base_quote(), quote_id="Q-LATE-1")
        self.assertEqual(first["status"], "COMPLETED")
        fb0 = first["result"]["fallback_reports"][0]
        row0 = first["result"]["frame"]["rows"][0]
        self.assertTrue(fb0["ood_rejected"])
        self.assertGreater(fb0["ood_distance"], 3.2)
        self.assertEqual(row0["feature_vector"][3], 8.57142857)

        corrected = self.engine.correct_and_retry_quote(
            "Q-LATE-1",
            {
                "estimated_toll_yuan": 3360.0,
                "historical_events": [
                    {"event_id": "P1", "lane_code": "COLD-XJ-03",
                     "event_ts_utc": "2026-06-10T09:00:00Z", "settled_rate_yuan": 11900.0},
                    {"event_id": "P2", "lane_code": "COLD-XJ-03",
                     "event_ts_utc": "2026-06-12T09:00:00Z", "settled_rate_yuan": 12100.0},
                ],
            },
        )
        self.assertEqual(corrected["attempt"], 2)
        fb1 = corrected["result"]["fallback_reports"][0]
        row1 = corrected["result"]["frame"]["rows"][0]
        self.assertFalse(fb1["ood_rejected"])
        self.assertLess(fb1["ood_distance"], 3.2)
        self.assertAlmostEqual(row1["feature_vector"][3], 1.2, places=6)

        record = self.engine.get_quote("Q-LATE-1")
        self.assertEqual(record["attempt"], 2)
        self.assertEqual(record["status"], "COMPLETED")
        self.assertEqual(len(record["attempt_history"]), 2)
        # Stored latest result is the corrected synchronous outcome.
        self.assertFalse(record["latest_result"]["fallback_reports"][0]["ood_rejected"])
        self.assertEqual(
            record["latest_result"]["frame"]["rows"][0]["feature_vector"],
            row1["feature_vector"],
        )
        # Two append-only journal lineage rows share the quote request id.
        entries = [e for e in self.engine.journal.recent_entries(limit=20)
                   if e.request_id == "Q-LATE-1"]
        self.assertEqual(len(entries), 2)

        # Independent solo recomputation under the pinned edition agrees.
        pinned = self.engine.registry.get_edition(record["ticket"]["pinned_edition_id"])
        merged = dict(_base_quote())
        merged.update({"estimated_toll_yuan": 3360.0})
        solo = self.engine.assemble_bid_requests("RECHECK", [merged], edition=pinned)
        self.assertEqual(solo["frame"]["rows"][0]["feature_vector"], row1["feature_vector"])
        self.assertEqual(
            solo["fallback_reports"][0]["ood_rejected"], fb1["ood_rejected"]
        )

    def test_invalid_correction_is_rejected_without_advancing_attempt(self) -> None:
        self.engine.submit_quote(_base_quote(), quote_id="Q-BAD-CORR")
        with self.assertRaises(FreightDomainError) as ctx:
            self.engine.correct_and_retry_quote(
                "Q-BAD-CORR", {"distance_km": "not-a-number"}
            )
        self.assertEqual(ctx.exception.code, "INVALID_QUOTE_BASIS")
        record = self.engine.get_quote("Q-BAD-CORR")
        self.assertEqual(record["attempt"], 1)

    def test_retry_keeps_acceptance_edition_pin_across_switch(self) -> None:
        ticket = self.engine.accept_quote(_base_quote(sample_id="PIN-1"), quote_id="Q-PIN")
        base_hash = ticket["pinned_config_hash"]
        base_id = ticket["pinned_edition_id"]
        self.assertEqual(base_id, "freight_schema_v2_base")

        rev = self.engine.registry.current_cursor().revision_num
        self.engine.switch_schema_edition(
            SchemaPublishRequest(
                edition_id="pin_v3", expected_revision=rev,
                valid_from_utc="2027-01-01T00:00:00Z", valid_until_utc="2028-01-01T00:00:00Z",
                corridor_bins=(0.0, 200.0, 600.0, 1200.0, 2400.0, 4500.0),
                tonnage_scale=35.0, toll_multiplier=1.15, ood_z_threshold=2.8,
            )
        )
        retry = self.engine.correct_and_retry_quote("Q-PIN", {"estimated_toll_yuan": 3360.0})
        self.assertEqual(retry["ticket"]["pinned_edition_id"], base_id)
        self.assertEqual(retry["ticket"]["pinned_config_hash"], base_hash)
        self.assertEqual(retry["result"]["frame"]["config_hash"], base_hash)


class TestVersionSwitchConcurrency(PeakSeasonRuntimeTestCase):
    def test_fault_replay_concurrent_intake_and_switch(self) -> None:
        report = run_fault_replay(self.engine, quotes=48, workers=6, seed=2611)
        self.assertTrue(report["passed"], msg=json.dumps(
            {"errors": report["worker_errors"], "audit": report["version_audit"],
             "equiv": report["equivalence_mismatches"]}, ensure_ascii=False, indent=2))
        self.assertEqual(report["quotes_completed"], 48)
        self.assertEqual(report["worker_errors"], [])
        self.assertTrue(report["version_audit"]["clean"])
        self.assertEqual(report["equivalence_mismatches"], [])
        self.assertGreaterEqual(
            sum(1 for ev in self.engine.switch_state()["recent_events"]
                if ev["state"] == "FAILED_ROLLED_BACK"),
            1,
        )

    def test_failed_and_rolled_back_versions_never_serve_new_quotes(self) -> None:
        # Stale CAS and overlap are rejected before the cursor moves.
        rev = self.engine.registry.current_cursor().revision_num
        stale = SchemaPublishRequest(
            edition_id="aborted_stale", expected_revision=0,
            valid_from_utc="2029-01-01T00:00:00Z", valid_until_utc="2030-01-01T00:00:00Z",
            corridor_bins=(0.0, 300.0, 1000.0),
            tonnage_scale=30.0, toll_multiplier=1.0,
        )
        with self.assertRaises(FreightDomainError) as ctx:
            self.engine.switch_schema_edition(stale)
        self.assertEqual(ctx.exception.code, "STALE_REVISION_CONFLICT")

        overlap = SchemaPublishRequest(
            edition_id="aborted_overlap", expected_revision=rev,
            valid_from_utc="2026-06-01T00:00:00Z", valid_until_utc="2026-07-01T00:00:00Z",
            corridor_bins=(0.0, 300.0, 1000.0),
            tonnage_scale=30.0, toll_multiplier=1.0,
        )
        with self.assertRaises(FreightDomainError) as ctx2:
            self.engine.switch_schema_edition(overlap)
        self.assertEqual(ctx2.exception.code, "SCHEMA_WINDOW_OVERLAP")
        self.assertEqual(self.engine.registry.current_cursor().active_edition_id,
                         "freight_schema_v2_base")

        # Post-commit fault is auto-rolled-back.
        rev = self.engine.registry.current_cursor().revision_num
        bad = SchemaPublishRequest(
            edition_id="aborted_postcommit", expected_revision=rev,
            valid_from_utc="2028-01-01T00:00:00Z", valid_until_utc="2029-01-01T00:00:00Z",
            corridor_bins=(0.0, 180.0, 520.0, 1100.0, 2300.0, 4200.0),
            tonnage_scale=33.0, toll_multiplier=1.22, ood_z_threshold=2.6,
        )
        bad_hash = bad.compute_config_hash()
        recovery = self.engine.switch_schema_edition(bad, fault="post_commit")
        self.assertFalse(recovery["ok"])
        self.assertTrue(recovery["rolled_back"])
        self.assertEqual(recovery["restored_edition"]["edition_id"], "freight_schema_v2_base")
        self.assertEqual(self.engine.registry.current_cursor().active_edition_id,
                         "freight_schema_v2_base")

        # A quote accepted after recovery is pinned to the restored base.
        submitted = self.engine.submit_quote(_base_quote(sample_id="AFTER-FAIL"),
                                             quote_id="Q-AFTER-FAIL")
        self.assertEqual(submitted["ticket"]["pinned_edition_id"], "freight_schema_v2_base")
        audit = self.engine.audit_quote_versions(
            forbidden_edition_ids=["aborted_stale", "aborted_overlap", "aborted_postcommit"],
            forbidden_config_hashes=[bad_hash],
        )
        self.assertTrue(audit["clean"], msg=json.dumps(audit, ensure_ascii=False))

    def test_concurrent_quote_threads_all_complete_with_consistent_pins(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        def worker(i: int) -> dict:
            return self.engine.submit_quote(
                _base_quote(sample_id=f"CONC-{i:03d}"), quote_id=f"Q-CONC-{i:03d}"
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(worker, range(40)))
        self.assertEqual(len(results), 40)
        for res in results:
            self.assertEqual(res["status"], "COMPLETED")
            self.assertEqual(res["ticket"]["pinned_edition_id"], "freight_schema_v2_base")
        state = self.engine.switch_state()
        self.assertEqual(state["counters"]["quotes_accepted"], 40)
        self.assertEqual(state["counters"]["quotes_completed"], 40)
        self.assertEqual(state["in_flight_quotes"], 0)

    def test_fallback_prior_caches_are_isolated_per_config_hash_under_threads(self) -> None:
        """Concurrent pinned editions must not overwrite each other's cold-start priors."""
        import dataclasses
        from concurrent.futures import ThreadPoolExecutor

        self.engine.fallback.seed_priors([
            HierarchicalLanePrior("global", "ALL", "hash_iso_base", 4.2, 0.85, 1.15, 0.35, 500),
            HierarchicalLanePrior("global", "ALL", "hash_iso_new", 5.5, 0.80, 1.40, 0.30, 200),
        ])
        window = SchemaWindow("2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z")
        ed_base = FeatureSchemaEdition(
            edition_id="ed_iso_base", revision_num=1, window=window,
            corridor_bins=(0.0, 150.0, 450.0, 900.0, 1800.0, 4000.0),
            tonnage_scale=30.0, toll_multiplier=1.0, ood_z_threshold=3.2,
            feature_names=(), config_hash="hash_iso_base", updated_at_utc="2026-01-01T00:00:00Z",
        )
        ed_new = dataclasses.replace(
            ed_base, edition_id="ed_iso_new", config_hash="hash_iso_new", toll_multiplier=1.2
        )
        errors: list[str] = []

        def worker(edition: FeatureSchemaEdition, expected_rate: float, rounds: int) -> None:
            try:
                for i in range(120):
                    res = self.engine.fallback.resolve_fallback(
                        f"ISO-{edition.config_hash}-{i}", "BRAND-NEW-LANE", "ZZ-QQ",
                        1.1, None, 500.0, edition,
                    )
                    if res.config_hash != edition.config_hash:
                        errors.append(f"hash mismatch {res.config_hash} != {edition.config_hash}")
                    if abs(res.prior_rate_per_km - expected_rate) > 1e-9:
                        errors.append(
                            f"{edition.config_hash}: rate={res.prior_rate_per_km} expected={expected_rate}"
                        )
            except Exception as exc:  # pragma: no cover - reported as failure
                errors.append(repr(exc))

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(worker, ed_base, 4.2, 120)] * 4 + [
                pool.submit(worker, ed_new, 5.5, 120)
            ] * 4
            for fut in futures:
                fut.result()
        self.assertEqual(errors, [])


class TestMixedBatchBenchmarkGate(PeakSeasonRuntimeTestCase):
    def test_ten_k_mixed_batch_speedup_and_memory_gate(self) -> None:
        # Best-of-3 cold runs per mode so shared-host scheduling noise cannot
        # mask the structural >=20% throughput gain or the RSS bound.
        report = run_isolated_benchmark(n=10_000, seed=2611, repeats=3)
        targets = report["targets"]
        self.assertTrue(
            targets["throughput_speedup_ge_target"],
            msg=f"speedup={targets['speedup']} < {targets['speedup_target']}",
        )
        self.assertGreaterEqual(targets["speedup"], 1.2)
        self.assertTrue(
            targets["peak_memory_not_exceeded"],
            msg=f"memory ratio={targets['memory_ratio_peak']} "
                f"base={targets['baseline_peak_rss_kb']} opt={targets['optimized_peak_rss_kb']}",
        )
        self.assertTrue(targets["targets_met"])
        self.assertGreater(
            report["optimized_runner_mixed"]["throughput_per_second"],
            report["baseline_engine_mixed"]["throughput_per_second"] * 1.2,
        )


class TestNewCliCommands(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT_DIR / "src") + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [sys.executable, "-m", "freight_bid_feats.cli", *args],
            cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, timeout=300,
        )

    def test_cli_fuzz_passes(self) -> None:
        proc = self._run_cli("fuzz", "--cases", "4", "--seed", "3")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["mismatch_count"], 0)

    def test_cli_fault_replay_passes(self) -> None:
        proc = self._run_cli("fault-replay", "--quotes", "24", "--workers", "4", "--seed", "5")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["passed"])
        self.assertTrue(payload["version_audit"]["clean"])

    def test_cli_bench_emits_gate_report(self) -> None:
        proc = self._run_cli("bench", "--n", "2000", "--seed", "9")
        self.assertEqual(proc.returncode, 0, msg=proc.stderr[-2000:])
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["benchmark"], "mixed_batch_10k")
        self.assertIn("targets", payload)
        self.assertIn("runner_mixed", payload["optimized_runner_mixed"]["mode"])
        self.assertIn("engine_mixed", payload["baseline_engine_mixed"]["mode"])


class TestNewHttpEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.daemon = create_server(
            host="127.0.0.1", port=0,
            db_path=Path(self.tmp.name) / "http_peak.sqlite3",
            config_path=CFG_PATH,
        )
        self.port = self.daemon.server_address[1]
        self.thread = threading.Thread(target=self.daemon.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.daemon.shutdown()
        self.daemon.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def _call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data,
            headers={"Content-Type": "application/json"}, method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_mixed_batch_quote_retry_and_switch_state_routes(self) -> None:
        status, routes = self._call("GET", "/routes")
        self.assertEqual(status, 200)
        paths = {r["path"] for r in routes["routes"]}
        for expected in ("/v1/batch/mixed", "/v1/quotes/submit", "/v1/quotes/correct-retry",
                         "/v1/schemas/switch", "/v1/schemas/rollback", "/v1/switch/state"):
            self.assertIn(expected, paths)

        status, mixed = self._call("POST", "/v1/batch/mixed", {
            "request_id": "HTTP-PEAK", "pad_to_batch": 8,
            "requests": [_base_quote(sample_id="HTTP-MIX-1"),
                         {**_base_quote(sample_id="HTTP-MIX-2"),
                          "lane_code": "SH-SZ-01", "province_pair": "SH-GD",
                          "distance_km": 1400.0, "estimated_toll_yuan": 1750.0}],
        })
        self.assertEqual(status, 200)
        self.assertEqual(mixed["padding_count"], 6)
        self.assertGreaterEqual(mixed["ood_rejected_count"], 1)

        status, submitted = self._call("POST", "/v1/quotes/submit",
                                       {"quote_id": "HTTP-Q", "basis": _base_quote()})
        self.assertEqual(status, 200)
        self.assertTrue(submitted["result"]["fallback_reports"][0]["ood_rejected"])

        status, retried = self._call("POST", "/v1/quotes/correct-retry",
                                     {"quote_id": "HTTP-Q", "correction": {"estimated_toll_yuan": 3360.0}})
        self.assertEqual(status, 200)
        self.assertEqual(retried["attempt"], 2)
        self.assertFalse(retried["result"]["fallback_reports"][0]["ood_rejected"])

        status, state = self._call("GET", "/v1/switch/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["policy"], "PIN_EDITION_AT_ACCEPT")
        self.assertEqual(state["active_cursor"]["active_edition_id"], "freight_schema_v2_base")


if __name__ == "__main__":
    unittest.main()
