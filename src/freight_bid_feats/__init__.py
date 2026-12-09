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
from freight_bid_feats.toll_drift_detector import (
    DriftEvaluationResult,
    TollDriftDetectorService,
)
from freight_bid_feats.trip_leakage_shield import TripLeakageShieldService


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

        self._bootstrap(config_path)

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

    def _seed_priors_for_edition(self, edition: FeatureSchemaEdition, raw_priors: Sequence[dict[str, Any]]) -> None:
        if not raw_priors:
            return
        priors = [
            HierarchicalLanePrior(
                scope_level=str(p["scope_level"]),
                scope_key=str(p["scope_key"]),
                config_hash=edition.config_hash,
                mean_rate_per_km=float(p["mean_rate_per_km"]) * edition.toll_multiplier,
                std_rate_per_km=float(p["std_rate_per_km"]),
                mean_toll_per_km=float(p["mean_toll_per_km"]) * edition.toll_multiplier,
                std_toll_per_km=float(p["std_toll_per_km"]),
                sample_count=int(p["sample_count"]),
            )
            for p in raw_priors
        ]
        self.fallback.seed_priors(priors)

    def publish_schema_edition(
        self,
        req: SchemaPublishRequest,
        priors: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        res = self.registry.publish_edition(req)
        edition: FeatureSchemaEdition = res["edition"]  # type: ignore[assignment]
        default_priors = priors if priors is not None else [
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
        ]
        self._seed_priors_for_edition(edition, default_priors)
        return {
            "edition": edition.to_dict(),
            "overlap_conflicts": res["overlap_conflicts"],
            "config_hash": edition.config_hash,
            "revision_num": edition.revision_num,
        }

    def assemble_bid_requests(
        self,
        request_id: str,
        raw_snapshots: Sequence[dict[str, Any]],
        pad_to_batch: int | None = None,
        instant_utc: str | None = None,
    ) -> dict[str, Any]:
        edition = (
            self.registry.edition_at(instant_utc)
            if instant_utc
            else self.registry.current_edition()
        )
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


__all__ = ["FreightFeatureEngine"]
