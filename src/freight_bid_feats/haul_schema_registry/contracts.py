"""Explicit contracts for freight feature schema editions and UTC effective windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from freight_bid_feats.core.freight_store import FreightDomainError, canonical_digest


def parse_utc_timestamp(ts_text: str) -> datetime:
    """Parse ISO-8601 timestamp (Z or offset) and normalize to timezone-aware UTC."""
    if not isinstance(ts_text, str) or not ts_text.strip():
        raise FreightDomainError("INVALID_TIMESTAMP", "Timestamp string must be non-empty")
    normalized = ts_text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise FreightDomainError("INVALID_TIMESTAMP", f"Malformed ISO timestamp: {ts_text}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc_timestamp(dt: datetime) -> str:
    """Format UTC datetime in canonical Z-suffixed ISO-8601 form."""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SchemaWindow:
    """Half-open effective time window [valid_from_utc, valid_until_utc)."""

    valid_from_utc: str
    valid_until_utc: str

    def __post_init__(self) -> None:
        start_dt = parse_utc_timestamp(self.valid_from_utc)
        end_dt = parse_utc_timestamp(self.valid_until_utc)
        if end_dt <= start_dt:
            raise FreightDomainError(
                "INVALID_SCHEMA_WINDOW",
                f"Half-open window requires valid_until_utc > valid_from_utc: [{self.valid_from_utc}, {self.valid_until_utc})",
            )

    def start_dt(self) -> datetime:
        return parse_utc_timestamp(self.valid_from_utc)

    def end_dt(self) -> datetime:
        return parse_utc_timestamp(self.valid_until_utc)

    def contains(self, instant_utc: str) -> bool:
        point = parse_utc_timestamp(instant_utc)
        return self.start_dt() <= point < self.end_dt()

    def overlaps(self, other: "SchemaWindow") -> bool:
        """Return True iff two half-open UTC intervals [a, b) and [c, d) intersect."""
        return self.start_dt() < other.end_dt() and other.start_dt() < self.end_dt()


@dataclass(frozen=True)
class FeatureSchemaEdition:
    """Immutable versioned freight feature contract."""

    edition_id: str
    revision_num: int
    window: SchemaWindow
    corridor_bins: tuple[float, ...]
    tonnage_scale: float
    toll_multiplier: float
    ood_z_threshold: float
    feature_names: tuple[str, ...]
    config_hash: str
    updated_at_utc: str
    is_active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "revision_num": self.revision_num,
            "valid_from_utc": self.window.valid_from_utc,
            "valid_until_utc": self.window.valid_until_utc,
            "corridor_bins": list(self.corridor_bins),
            "tonnage_scale": self.tonnage_scale,
            "toll_multiplier": self.toll_multiplier,
            "ood_z_threshold": self.ood_z_threshold,
            "feature_names": list(self.feature_names),
            "config_hash": self.config_hash,
            "updated_at_utc": self.updated_at_utc,
            "is_active": self.is_active,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FeatureSchemaEdition":
        window = SchemaWindow(
            valid_from_utc=str(raw["valid_from_utc"]),
            valid_until_utc=str(raw["valid_until_utc"]),
        )
        return cls(
            edition_id=str(raw["edition_id"]),
            revision_num=int(raw["revision_num"]),
            window=window,
            corridor_bins=tuple(float(v) for v in raw["corridor_bins"]),
            tonnage_scale=float(raw["tonnage_scale"]),
            toll_multiplier=float(raw["toll_multiplier"]),
            ood_z_threshold=float(raw["ood_z_threshold"]),
            feature_names=tuple(str(v) for v in raw["feature_names"]),
            config_hash=str(raw["config_hash"]),
            updated_at_utc=str(raw["updated_at_utc"]),
            is_active=bool(raw.get("is_active", True)),
        )


@dataclass(frozen=True)
class SchemaPublishRequest:
    """Command payload for publishing or updating a schema edition under CAS lock."""

    edition_id: str
    expected_revision: int
    valid_from_utc: str
    valid_until_utc: str
    corridor_bins: tuple[float, ...]
    tonnage_scale: float
    toll_multiplier: float
    ood_z_threshold: float = 3.2
    feature_names: tuple[str, ...] = (
        "norm_distance_km",
        "ton_km_density",
        "axle_load_ratio",
        "toll_per_km",
        "corridor_bin_idx",
        "lane_prior_rate",
    )
    allow_overlap_override: bool = False
    extra_params: dict[str, Any] = field(default_factory=dict)

    def compute_config_hash(self) -> str:
        canonical_spec = {
            "edition_id": self.edition_id,
            "corridor_bins": [round(float(x), 6) for x in self.corridor_bins],
            "tonnage_scale": round(float(self.tonnage_scale), 6),
            "toll_multiplier": round(float(self.toll_multiplier), 6),
            "ood_z_threshold": round(float(self.ood_z_threshold), 6),
            "feature_names": list(self.feature_names),
            "extra_params": self.extra_params,
        }
        return canonical_digest(canonical_spec)


@dataclass(frozen=True)
class SchemaCursor:
    """Active schema edition pointer persisted in SQLite WAL."""

    active_edition_id: str
    revision_num: int
    config_hash: str
    updated_at_utc: str
