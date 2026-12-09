"""Top-level orchestration facade for freight_bid_feats."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from freight_bid_feats.bid_feature_assembler import (
    AssembledBidFrame,
    AssemblerInputItem,
    BidFeatureAssemblerService,
)
from freight_bid_feats.cold_lane_fallback import (
    ColdLaneFallbackService,
    HierarchicalLanePrior,
)
from freight_bid_feats.core.freight_store import FreightSqliteStorage, read_json_file
from freight_bid_feats.haul_feat_journal import HaulFeatJournalService
from freight_bid_feats.haul_schema_registry import (
    FeatureSchemaEdition,
    HaulSchemaRegistryService,
    SchemaPublishRequest,
)
from freight_bid_feats.lane_feature_bridge import (
    LaneFeatureBridgeService,
    LegacyHaulSnapshot,
)
from freight_bid_feats.mixed_batch import (
    MixedBatchReport,
    MixedBatchRunner,
    QuoteOutcome,
    generate_mixed_requests,
    shuffled,
)
from freight_bid_feats.mixed_batch.benchmark import (
    measure_mode,
    run_benchmark,
    run_inprocess_benchmark,
    run_isolated_benchmark,
)
from freight_bid_feats.mixed_batch.fault_replay import run_fault_replay
from freight_bid_feats.mixed_batch.fuzzing import run_invariance_fuzz
from freight_bid_feats.quote_intake import (
    QuoteIntakeService,
    QuoteRecord,
    QuoteTicket,
    merge_correction,
)
from freight_bid_feats.toll_drift_detector import (
    DriftEvaluationResult,
    TollDriftDetectorService,
)
from freight_bid_feats.trip_leakage_shield import TripLeakageShieldService
from freight_bid_feats.version_switch import (
    EditionSwitchCoordinator,
    EditionSwitchInjectedFailure,
)


class FreightFeatureEngine:
    """Coordinates schema registry, feature bridging, leakage shield, drift check, fallback, packing, and journal."""

    def __init__(
        self,
        db_path: str | Path,
        config_path: str | Path | None = None,
        snapshot_path: str | Path | None = None,
    ) -> None:
        self.storage = FreightSqliteStorage(db_path)
        self.registry = HaulSchemaRegistryService(self.storage, snapshot_path=snapshot_path)
        self.bridge = LaneFeatureBridgeService()
        self.leakage_shield = TripLeakageShieldService(strict_reject_mode=False)
        self.drift_detector = TollDriftDetectorService()
        self.fallback = ColdLaneFallbackService(self.storage)
        self.assembler = BidFeatureAssemblerService()
        self.journal = HaulFeatJournalService(self.storage)

        # Wire config_hash invalidation across 3 downstream modules (TRAP-54)
        self.registry.register_invalidation_hook(self.bridge.on_schema_changed)
        self.registry.register_invalidation_hook(self.fallback.on_schema_changed)
        self.registry.register_invalidation_hook(self.assembler.on_schema_changed)

        # Peak-season runtime: guarded version switches + quote intake pinning +
        # the cache-free batch-invariant mixed-batch runner.
        self.switch_coordinator = EditionSwitchCoordinator(self.registry, self.storage)
        self.version_switch = self.switch_coordinator
        self.quote_intake = QuoteIntakeService(self)
        self.quote_service = self.quote_intake
        self.mixed_batch = MixedBatchRunner(self)
        self.mixed_batch_runner = self.mixed_batch
        self.batch_runner = self.mixed_batch

        self._bootstrap(config_path)

    def current_edition(self) -> FeatureSchemaEdition:
        """Return the committed active edition through the switch gate.

        The gate makes acceptance/assembly pointer reads linearizable with a
        guarded switch attempt, so a request can never observe a candidate that
        is about to fail and roll back. The returned immutable edition object
        remains valid for the whole request even if a switch commits later.
        """
        with self.switch_coordinator.gate:
            return self.registry.current_edition()

    def _bootstrap(self, config_path: str | Path | None) -> None:
        if config_path and Path(config_path).is_file():
            cfg = read_json_file(config_path)
        else:
            cfg = {
                "default_edition": {
                    "edition_id": "freight_schema_v2_base",
                    "expected_revision": 0,
                    "valid_from_utc": "2026-01-01T00:00:00Z",
                    "valid_until_utc": "2027-01-01T00:00:00Z",
                    "corridor_bins": [0.0, 150.0, 450.0, 900.0, 1800.0, 4000.0],
                    "tonnage_scale": 30.0,
                    "toll_multiplier": 1.0,
                    "ood_z_threshold": 3.2,
                },
                "seed_priors": [
                    {
                        "scope_level": "lane",
                        "scope_key": "SH-SZ-01",
                        "mean_rate_per_km": 4.65,
                        "std_rate_per_km": 0.45,
                        "mean_toll_per_km": 1.25,
                        "std_toll_per_km": 0.20,
                        "sample_count": 48,
                    },
                    {
                        "scope_level": "province_pair",
                        "scope_key": "SH-GD",
                        "mean_rate_per_km": 4.40,
                        "std_rate_per_km": 0.60,
                        "mean_toll_per_km": 1.18,
                        "std_toll_per_km": 0.25,
                        "sample_count": 26,
                    },
                    {
                        "scope_level": "global",
                        "scope_key": "ALL",
                        "mean_rate_per_km": 4.20,
                        "std_rate_per_km": 0.85,
                        "mean_toll_per_km": 1.15,
                        "std_toll_per_km": 0.35,
                        "sample_count": 500,
                    },
                ],
            }

        ed_cfg = cfg["default_edition"]
        edition = self.registry.ensure_default_edition(
            SchemaPublishRequest(
                edition_id=str(ed_cfg["edition_id"]),
                expected_revision=int(ed_cfg["expected_revision"]),
                valid_from_utc=str(ed_cfg["valid_from_utc"]),
                valid_until_utc=str(ed_cfg["valid_until_utc"]),
                corridor_bins=tuple(float(v) for v in ed_cfg["corridor_bins"]),
                tonnage_scale=float(ed_cfg["tonnage_scale"]),
                toll_multiplier=float(ed_cfg["toll_multiplier"]),
                ood_z_threshold=float(ed_cfg.get("ood_z_threshold", 3.2)),
            )
        )
        self._seed_priors_for_edition(edition, cfg.get("seed_priors", []))

    def _seed_priors_for_hash(
        self,
        config_hash: str,
        toll_multiplier: float,
        raw_priors: Sequence[dict[str, Any]],
    ) -> int:
        if not raw_priors:
            return 0
        priors = [
            HierarchicalLanePrior(
                scope_level=str(p["scope_level"]),
                scope_key=str(p["scope_key"]),
                config_hash=config_hash,
                mean_rate_per_km=float(p["mean_rate_per_km"]) * toll_multiplier,
                std_rate_per_km=float(p["std_rate_per_km"]),
                mean_toll_per_km=float(p["mean_toll_per_km"]) * toll_multiplier,
                std_toll_per_km=float(p["std_toll_per_km"]),
                sample_count=int(p["sample_count"]),
            )
            for p in raw_priors
        ]
        return self.fallback.seed_priors(priors)

    def _seed_priors_for_edition(self, edition: FeatureSchemaEdition, raw_priors: Sequence[dict[str, Any]]) -> None:
        self._seed_priors_for_hash(edition.config_hash, edition.toll_multiplier, raw_priors)

    @staticmethod
    def default_seed_priors() -> list[dict[str, Any]]:
        return [
            {
                "scope_level": "lane",
                "scope_key": "SH-SZ-01",
                "mean_rate_per_km": 4.65,
                "std_rate_per_km": 0.45,
                "mean_toll_per_km": 1.25,
                "std_toll_per_km": 0.20,
                "sample_count": 48,
            },
            {
                "scope_level": "province_pair",
                "scope_key": "SH-GD",
                "mean_rate_per_km": 4.40,
                "std_rate_per_km": 0.60,
                "mean_toll_per_km": 1.18,
                "std_toll_per_km": 0.25,
                "sample_count": 26,
            },
            {
                "scope_level": "province_pair",
                "scope_key": "BJ-TJ",
                "mean_rate_per_km": 5.10,
                "std_rate_per_km": 0.55,
                "mean_toll_per_km": 1.35,
                "std_toll_per_km": 0.22,
                "sample_count": 19,
            },
            {
                "scope_level": "global",
                "scope_key": "ALL",
                "mean_rate_per_km": 4.20,
                "std_rate_per_km": 0.85,
                "mean_toll_per_km": 1.15,
                "std_toll_per_km": 0.35,
                "sample_count": 500,
            },
        ]

    def publish_schema_edition(
        self,
        req: SchemaPublishRequest,
        priors: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # Seed the candidate config_hash priors BEFORE the cursor commit so that
        # a concurrent request observing the new edition never finds an empty
        # prior table (which would silently fall back to hard-coded globals).
        effective_priors = list(priors) if priors is not None else self.default_seed_priors()
        self._seed_priors_for_hash(req.compute_config_hash(), float(req.toll_multiplier), effective_priors)
        res = self.registry.publish_edition(req)
        edition: FeatureSchemaEdition = res["edition"]  # type: ignore[assignment]
        return {
            "edition": edition.to_dict(),
            "overlap_conflicts": res["overlap_conflicts"],
            "config_hash": edition.config_hash,
            "revision_num": edition.revision_num,
        }

    def _guarded_publish(
        self,
        req: SchemaPublishRequest,
        priors: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Pre-seed candidate priors then run the registry CAS/window publish.

        Returns the registry service result (with the immutable
        ``FeatureSchemaEdition`` object) for the switch coordinator.
        """
        effective_priors = list(priors) if priors is not None else self.default_seed_priors()
        self._seed_priors_for_hash(req.compute_config_hash(), float(req.toll_multiplier), effective_priors)
        return self.registry.publish_edition(req)

    def switch_schema_edition(
        self,
        req: SchemaPublishRequest,
        priors: Sequence[dict[str, Any]] | None = None,
        fault: str | None = None,
    ) -> dict[str, Any]:
        """Guarded concurrent switch with gate, pre-seeded priors and auto-rollback."""
        return self.switch_coordinator.switch_edition(
            req,
            publisher=self._guarded_publish,
            priors=priors,
            fault=fault,
        )

    def rollback_schema_edition(self, edition_id: str, expected_revision: int, reason: str | None = None) -> dict[str, Any]:
        return self.switch_coordinator.rollback(edition_id, expected_revision, reason=reason)

    def switch_state(self) -> dict[str, Any]:
        return self.switch_coordinator.status()

    def assemble_bid_requests(
        self,
        request_id: str,
        raw_snapshots: Sequence[dict[str, Any]],
        pad_to_batch: int | None = None,
        instant_utc: str | None = None,
        edition: FeatureSchemaEdition | None = None,
    ) -> dict[str, Any]:
        if edition is not None:
            resolved_edition = edition
        elif instant_utc:
            resolved_edition = self.registry.edition_at(instant_utc)
        else:
            resolved_edition = self.current_edition()
        edition = resolved_edition
        snapshots = [LegacyHaulSnapshot.from_dict(item) for item in raw_snapshots]
        items: list[AssemblerInputItem] = []
        leakage_reports = []
        fallback_reports = []

        for snap in snapshots:
            bridged = self.bridge.bridge_one(snap, edition)
            leak = self.leakage_shield.guard_sample(
                sample_id=snap.sample_id,
                request_ts_utc=snap.request_ts_utc,
                metadata=snap.metadata,
                historical_events=snap.historical_events,
            )
            fb = self.fallback.resolve_fallback(
                sample_id=snap.sample_id,
                lane_code=snap.lane_code,
                province_pair=snap.province_pair,
                observed_toll_per_km=bridged.toll_per_km,
                historical_mean_rate=leak.historical_mean_rate,
                distance_km=snap.distance_km,
                edition=edition,
            )
            items.append(AssemblerInputItem(bridged=bridged, leakage=leak, fallback=fb))
            leakage_reports.append(leak.to_dict())
            fallback_reports.append(fb.to_dict())

        frame: AssembledBidFrame = self.assembler.assemble_frame(
            request_id=request_id,
            items=items,
            edition=edition,
            pad_to_batch=pad_to_batch,
        )
        journal_entry = self.journal.record_frame(frame)
        return {
            "frame": frame.to_dict(),
            "leakage_reports": leakage_reports,
            "fallback_reports": fallback_reports,
            "journal_entry": journal_entry.to_dict(),
        }

    # ------------------------------------------------------------------
    # Peak-season mixed-batch runtime conveniences
    # ------------------------------------------------------------------
    def run_mixed_batch(
        self,
        request_id: str,
        raw_snapshots: Sequence[dict[str, Any]],
        pad_to_batch: int | None = None,
        edition: FeatureSchemaEdition | None = None,
        chunk_size: int = 256,
        persist_journal: bool = True,
    ) -> dict[str, Any]:
        report = self.mixed_batch.run_mixed_batch(
            request_id=request_id,
            raw_snapshots=raw_snapshots,
            edition=edition,
            pad_to_batch=pad_to_batch,
            chunk_size=chunk_size,
            persist_journal=persist_journal,
        )
        return report.to_dict()

    # Descriptive aliases used by the CLI/HTTP surface and external callers.
    def assemble_mixed_batch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.run_mixed_batch(*args, **kwargs)

    def process_mixed_batch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.run_mixed_batch(*args, **kwargs)

    # ------------------------------------------------------------------
    # Quote intake / late correction retry conveniences
    # ------------------------------------------------------------------
    def accept_quote(self, basis: dict[str, Any], quote_id: str | None = None) -> dict[str, Any]:
        return self.quote_intake.accept(basis, quote_id=quote_id).to_dict()

    def submit_quote(self, basis: dict[str, Any], quote_id: str | None = None) -> dict[str, Any]:
        return self.quote_intake.submit(basis, quote_id=quote_id)

    def process_quote(self, quote_id: str) -> dict[str, Any]:
        return self.quote_intake.process(quote_id)

    def correct_and_retry_quote(self, quote_id: str, correction: dict[str, Any]) -> dict[str, Any]:
        return self.quote_intake.correct_and_retry(quote_id, correction)

    def retry_quote(self, quote_id: str, correction: dict[str, Any] | None = None) -> dict[str, Any]:
        if correction is None:
            return self.quote_intake.process(quote_id)
        return self.quote_intake.correct_and_retry(quote_id, correction)

    def get_quote(self, quote_id: str) -> dict[str, Any] | None:
        record = self.quote_intake.get_quote(quote_id)
        return record.to_dict() if record is not None else None

    def list_quotes(self, limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.quote_intake.list_quotes(limit=limit, status=status)]

    def audit_quote_versions(
        self,
        forbidden_edition_ids: Sequence[str] | None = None,
        forbidden_config_hashes: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return self.quote_intake.audit_forbidden_versions(
            forbidden_edition_ids=forbidden_edition_ids,
            forbidden_config_hashes=forbidden_config_hashes,
        )

    def evaluate_toll_drift(
        self,
        feature_name: str,
        baseline: Sequence[float | None],
        current: Sequence[float | None],
    ) -> DriftEvaluationResult:
        return self.drift_detector.evaluate_drift(
            feature_name=feature_name,
            baseline=baseline,
            current=current,
        )


__all__ = [
    "FreightFeatureEngine",
    # Peak-season mixed-batch runtime
    "MixedBatchRunner",
    "MixedBatchReport",
    "QuoteOutcome",
    "generate_mixed_requests",
    "shuffled",
    "run_invariance_fuzz",
    "run_fault_replay",
    "run_benchmark",
    "run_isolated_benchmark",
    "run_inprocess_benchmark",
    "measure_mode",
    # Quote intake / late correction retry
    "QuoteIntakeService",
    "QuoteTicket",
    "QuoteRecord",
    "merge_correction",
    # Version switch coordination
    "EditionSwitchCoordinator",
    "EditionSwitchInjectedFailure",
]
