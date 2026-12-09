"""SQLite WAL edition persistence with half-open window overlap checks and CAS locking."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from freight_bid_feats.core.freight_store import (
    FreightDomainError,
    FreightSqliteStorage,
    write_json_atomic,
)
from freight_bid_feats.haul_schema_registry.contracts import (
    FeatureSchemaEdition,
    SchemaCursor,
    SchemaPublishRequest,
    SchemaWindow,
    format_utc_timestamp,
    parse_utc_timestamp,
)


def _utc_now_iso() -> str:
    return format_utc_timestamp(datetime.now(timezone.utc))


class SchemaEditionRepository:
    """Persistent registry enforcing TRAP-25 half-open windows and TRAP-26 optimistic locking."""

    def __init__(self, storage: FreightSqliteStorage, snapshot_path: str | Path | None = None) -> None:
        self._storage = storage
        self._snapshot_path = Path(snapshot_path) if snapshot_path else None

    def _row_to_edition(self, row: object) -> FeatureSchemaEdition:
        spec = json.loads(row["spec_json"])  # type: ignore[index]
        return FeatureSchemaEdition(
            edition_id=str(row["edition_id"]),  # type: ignore[index]
            revision_num=int(row["revision_num"]),  # type: ignore[index]
            window=SchemaWindow(
                valid_from_utc=str(row["valid_from_utc"]),  # type: ignore[index]
                valid_until_utc=str(row["valid_until_utc"]),  # type: ignore[index]
            ),
            corridor_bins=tuple(float(v) for v in spec["corridor_bins"]),
            tonnage_scale=float(spec["tonnage_scale"]),
            toll_multiplier=float(spec["toll_multiplier"]),
            ood_z_threshold=float(spec["ood_z_threshold"]),
            feature_names=tuple(str(v) for v in spec["feature_names"]),
            config_hash=str(row["config_hash"]),  # type: ignore[index]
            updated_at_utc=str(row["updated_at_utc"]),  # type: ignore[index]
            is_active=bool(int(row["is_active"])),  # type: ignore[index]
        )

    def _validate_bins(self, bins: tuple[float, ...]) -> None:
        if len(bins) < 2:
            raise FreightDomainError("INVALID_BINS", "corridor_bins must contain at least 2 boundaries")
        for idx in range(1, len(bins)):
            if bins[idx] <= bins[idx - 1]:
                raise FreightDomainError("INVALID_BINS", f"corridor_bins must be strictly increasing: {bins}")

    def list_all(self) -> list[FeatureSchemaEdition]:
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM schema_editions ORDER BY revision_num ASC, valid_from_utc ASC"
            ).fetchall()
        return [self._row_to_edition(row) for row in rows]

    def get_cursor(self) -> SchemaCursor | None:
        with self._storage.read_conn() as conn:
            row = conn.execute("SELECT * FROM schema_cursor WHERE singleton_id = 1").fetchone()
        if row is None:
            return None
        return SchemaCursor(
            active_edition_id=str(row["active_edition_id"]),
            revision_num=int(row["revision_num"]),
            config_hash=str(row["config_hash"]),
            updated_at_utc=str(row["updated_at_utc"]),
        )

    def get_active_edition(self) -> FeatureSchemaEdition:
        cursor = self.get_cursor()
        if cursor is None:
            raise FreightDomainError("NO_ACTIVE_SCHEMA", "No schema edition has been published yet")
        return self.get_edition_by_id(cursor.active_edition_id)

    def get_edition_by_id(self, edition_id: str) -> FeatureSchemaEdition:
        """Load any persisted edition (including rolled-back candidates) by id."""
        with self._storage.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM schema_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
        if row is None:
            raise FreightDomainError(
                "EDITION_NOT_FOUND",
                f"Unknown edition_id: {edition_id}",
                {"edition_id": edition_id},
            )
        return self._row_to_edition(row)

    def find_edition_for_instant(self, instant_utc: str) -> FeatureSchemaEdition:
        """Select the unique active edition whose half-open UTC window [from, until) contains instant_utc."""
        target_iso = format_utc_timestamp(parse_utc_timestamp(instant_utc))
        matches = [
            ed for ed in self.list_all()
            if ed.is_active and ed.window.contains(target_iso)
        ]
        if not matches:
            raise FreightDomainError(
                "SCHEMA_WINDOW_MISS",
                f"No active schema edition covers UTC instant {target_iso}",
                {"instant_utc": target_iso},
            )
        if len(matches) > 1:
            raise FreightDomainError(
                "SCHEMA_WINDOW_AMBIGUOUS",
                f"Multiple schema editions overlap at {target_iso}",
                {"editions": [m.edition_id for m in matches]},
            )
        return matches[0]

    def publish_with_cas(self, req: SchemaPublishRequest) -> tuple[FeatureSchemaEdition, list[str]]:
        """Publish new or updated schema edition enforcing TRAP-25 half-open overlap & TRAP-26 CAS lock."""
        self._validate_bins(req.corridor_bins)
        norm_from = format_utc_timestamp(parse_utc_timestamp(req.valid_from_utc))
        norm_until = format_utc_timestamp(parse_utc_timestamp(req.valid_until_utc))
        candidate_window = SchemaWindow(valid_from_utc=norm_from, valid_until_utc=norm_until)
        config_hash = req.compute_config_hash()
        now_iso = _utc_now_iso()
        overlap_conflicts: list[str] = []

        with self._storage.write_tx() as conn:
            cursor_row = conn.execute("SELECT * FROM schema_cursor WHERE singleton_id = 1").fetchone()
            current_rev = int(cursor_row["revision_num"]) if cursor_row is not None else 0
            # TRAP-26: optimistic locking rejects stale expected_revision
            if req.expected_revision != current_rev:
                raise FreightDomainError(
                    "STALE_REVISION_CONFLICT",
                    f"Optimistic lock failed: expected_revision={req.expected_revision}, current={current_rev}",
                    {"expected_revision": req.expected_revision, "current_revision": current_rev},
                )

            existing_rows = conn.execute(
                "SELECT * FROM schema_editions WHERE edition_id != ? AND is_active = 1",
                (req.edition_id,),
            ).fetchall()
            for row in existing_rows:
                other = self._row_to_edition(row)
                # TRAP-25: half-open interval overlap detection
                if candidate_window.overlaps(other.window):
                    overlap_conflicts.append(other.edition_id)

            if overlap_conflicts and not req.allow_overlap_override:
                raise FreightDomainError(
                    "SCHEMA_WINDOW_OVERLAP",
                    f"Effective window [{norm_from}, {norm_until}) overlaps existing editions: {overlap_conflicts}",
                    {"conflicting_editions": overlap_conflicts},
                )

            next_rev = current_rev + 1
            spec_payload = {
                "corridor_bins": list(req.corridor_bins),
                "tonnage_scale": float(req.tonnage_scale),
                "toll_multiplier": float(req.toll_multiplier),
                "ood_z_threshold": float(req.ood_z_threshold),
                "feature_names": list(req.feature_names),
                "extra_params": req.extra_params,
            }
            conn.execute(
                """
                INSERT INTO schema_editions (
                    edition_id, revision_num, valid_from_utc, valid_until_utc,
                    config_hash, spec_json, is_active, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(edition_id) DO UPDATE SET
                    revision_num = excluded.revision_num,
                    valid_from_utc = excluded.valid_from_utc,
                    valid_until_utc = excluded.valid_until_utc,
                    config_hash = excluded.config_hash,
                    spec_json = excluded.spec_json,
                    is_active = 1,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    req.edition_id,
                    next_rev,
                    norm_from,
                    norm_until,
                    config_hash,
                    json.dumps(spec_payload, sort_keys=True),
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO schema_cursor (
                    singleton_id, active_edition_id, revision_num, config_hash, updated_at_utc
                ) VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(singleton_id) DO UPDATE SET
                    active_edition_id = excluded.active_edition_id,
                    revision_num = excluded.revision_num,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (req.edition_id, next_rev, config_hash, now_iso),
            )

        edition = self.get_active_edition()
        self._flush_snapshot_if_configured()
        return edition, overlap_conflicts

    def activate_existing(self, edition_id: str, expected_revision: int) -> FeatureSchemaEdition:
        """Switch active pointer back to an existing edition under CAS optimistic locking."""
        now_iso = _utc_now_iso()
        with self._storage.write_tx() as conn:
            cursor_row = conn.execute("SELECT * FROM schema_cursor WHERE singleton_id = 1").fetchone()
            current_rev = int(cursor_row["revision_num"]) if cursor_row is not None else 0
            if expected_revision != current_rev:
                raise FreightDomainError(
                    "STALE_REVISION_CONFLICT",
                    f"Rollback lock failed: expected_revision={expected_revision}, current={current_rev}",
                    {"expected_revision": expected_revision, "current_revision": current_rev},
                )
            target = conn.execute(
                "SELECT * FROM schema_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            if target is None:
                raise FreightDomainError("EDITION_NOT_FOUND", f"Unknown edition_id: {edition_id}")
            next_rev = current_rev + 1
            conn.execute(
                "UPDATE schema_editions SET is_active = 1, revision_num = ?, updated_at_utc = ? WHERE edition_id = ?",
                (next_rev, now_iso, edition_id),
            )
            conn.execute(
                """
                UPDATE schema_cursor
                SET active_edition_id = ?, revision_num = ?, config_hash = ?, updated_at_utc = ?
                WHERE singleton_id = 1
                """,
                (edition_id, next_rev, str(target["config_hash"]), now_iso),
            )
        edition = self.get_active_edition()
        self._flush_snapshot_if_configured()
        return edition

    def _flush_snapshot_if_configured(self) -> None:
        if self._snapshot_path is None:
            return
        cursor = self.get_cursor()
        editions = [ed.to_dict() for ed in self.list_all()]
        write_json_atomic(
            self._snapshot_path,
            {
                "cursor": {
                    "active_edition_id": cursor.active_edition_id,
                    "revision_num": cursor.revision_num,
                    "config_hash": cursor.config_hash,
                    "updated_at_utc": cursor.updated_at_utc,
                }
                if cursor
                else None,
                "editions": editions,
            },
        )
