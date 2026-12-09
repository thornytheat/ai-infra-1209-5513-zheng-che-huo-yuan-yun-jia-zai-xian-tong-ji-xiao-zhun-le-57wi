"""SQLite WAL lineage ledger for assembled bid feature frames."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from freight_bid_feats.bid_feature_assembler.contracts import AssembledBidFrame
from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_feat_journal.contracts import (
    HaulJournalEntry,
    LineageSummary,
)


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class HaulLineageLedger:
    """Appends and queries feature frame provenance in SQLite WAL."""

    def __init__(self, storage: FreightSqliteStorage) -> None:
        self._storage = storage

    def append_frame(
        self,
        frame: AssembledBidFrame,
        payload_dict: dict[str, Any] | None = None,
    ) -> HaulJournalEntry:
        created_at = _now_utc_z()
        payload_obj = payload_dict if payload_dict is not None else frame.to_dict()
        payload_text = json.dumps(payload_obj, sort_keys=True, ensure_ascii=False)
        with self._storage.write_tx() as conn:
            cursor = conn.execute(
                """
                INSERT INTO haul_audit_log (
                    request_id, edition_id, config_hash, frame_digest,
                    batch_size, fallback_count, leakage_rejected,
                    status_code, payload_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    frame.request_id,
                    frame.edition_id,
                    frame.config_hash,
                    frame.frame_digest,
                    frame.valid_sample_count,
                    frame.fallback_count,
                    frame.leakage_rejected_count,
                    frame.status_code,
                    payload_text,
                    created_at,
                ),
            )
            audit_id = int(cursor.lastrowid or 0)
        return HaulJournalEntry(
            audit_id=audit_id,
            request_id=frame.request_id,
            edition_id=frame.edition_id,
            config_hash=frame.config_hash,
            frame_digest=frame.frame_digest,
            batch_size=frame.valid_sample_count,
            fallback_count=frame.fallback_count,
            leakage_rejected=frame.leakage_rejected_count,
            status_code=frame.status_code,
            created_at_utc=created_at,
        )

    def fetch_recent(self, limit: int = 20, config_hash: str | None = None) -> list[HaulJournalEntry]:
        safe_limit = max(1, min(int(limit), 200))
        with self._storage.read_conn() as conn:
            if config_hash:
                rows = conn.execute(
                    """
                    SELECT audit_id, request_id, edition_id, config_hash, frame_digest,
                           batch_size, fallback_count, leakage_rejected, status_code, created_at_utc
                    FROM haul_audit_log
                    WHERE config_hash = ?
                    ORDER BY audit_id DESC LIMIT ?
                    """,
                    (config_hash, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT audit_id, request_id, edition_id, config_hash, frame_digest,
                           batch_size, fallback_count, leakage_rejected, status_code, created_at_utc
                    FROM haul_audit_log
                    ORDER BY audit_id DESC LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
        return [
            HaulJournalEntry(
                audit_id=int(r["audit_id"]),
                request_id=str(r["request_id"]),
                edition_id=str(r["edition_id"]),
                config_hash=str(r["config_hash"]),
                frame_digest=str(r["frame_digest"]),
                batch_size=int(r["batch_size"]),
                fallback_count=int(r["fallback_count"]),
                leakage_rejected=int(r["leakage_rejected"]),
                status_code=str(r["status_code"]),
                created_at_utc=str(r["created_at_utc"]),
            )
            for r in rows
        ]

    def summarize(self) -> LineageSummary:
        with self._storage.read_conn() as conn:
            agg = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(fallback_count), 0) AS fb_sum,
                       COALESCE(SUM(leakage_rejected), 0) AS lk_sum
                FROM haul_audit_log
                """
            ).fetchone()
            hashes = conn.execute(
                "SELECT DISTINCT config_hash FROM haul_audit_log ORDER BY config_hash ASC"
            ).fetchall()
            latest = conn.execute(
                "SELECT edition_id, config_hash FROM haul_audit_log ORDER BY audit_id DESC LIMIT 1"
            ).fetchone()
        return LineageSummary(
            total_frames=int(agg["cnt"]) if agg else 0,
            distinct_config_hashes=tuple(str(r["config_hash"]) for r in hashes),
            total_fallbacks=int(agg["fb_sum"]) if agg else 0,
            total_leakage_blocks=int(agg["lk_sum"]) if agg else 0,
            latest_edition_id=str(latest["edition_id"]) if latest else None,
            latest_config_hash=str(latest["config_hash"]) if latest else None,
        )
