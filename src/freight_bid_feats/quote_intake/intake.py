"""Quote intake, late-basis correction retry, and synchronous cold-start/feature updates.

A quote is accepted once (its edition pin is taken from the switch gate) and
may be retried any number of times after its basis is corrected. Every retry
re-runs the full pipeline under the quote's pinned edition and persists the
complete result -- cold-start resolution/OOD decision AND final feature row --
as the quote's latest result in one transaction, plus an immutable attempt
lineage row.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Sequence

from freight_bid_feats.core.freight_store import FreightDomainError
from freight_bid_feats.lane_feature_bridge.contracts import LegacyHaulSnapshot
from freight_bid_feats.quote_intake.contracts import (
    QUOTE_ACCEPTED,
    QUOTE_COMPLETED,
    QUOTE_FAILED,
    QUOTE_PROCESSING,
    QUOTE_RETRYING,
    QuoteRecord,
    QuoteTicket,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_basis(raw: dict[str, Any]) -> LegacyHaulSnapshot:
    """Validate/normalize a quote basis, converting parse failures to domain errors."""
    try:
        return LegacyHaulSnapshot.from_dict(raw)
    except (ValueError, TypeError, KeyError) as exc:
        raise FreightDomainError(
            "INVALID_QUOTE_BASIS", f"Quote basis is not a valid haul snapshot: {exc}"
        ) from exc


def merge_correction(old_basis: dict[str, Any], correction: dict[str, Any]) -> dict[str, Any]:
    """Merge a late-arriving correction into the stored quote basis.

    Accepted shapes:

    * a flat field patch (``{"distance_km": 900, ...}``);
    * ``{"basis": {...}}`` / ``{"corrected_basis": {...}}`` /
      ``{"basis_patch": {...}}`` carrying a full or partial basis;
    * ``{"correction": {...}}`` nested patch.

    Nested ``historical_events`` / ``metadata`` are replaced wholesale when
    present in the patch (they are coherent per-basis collections).
    """
    if not isinstance(correction, dict):
        raise FreightDomainError("INVALID_CORRECTION", "Correction must be a JSON object")
    patch: Any = correction
    for wrapper in ("basis", "corrected_basis", "basis_patch", "correction"):
        if wrapper in correction and isinstance(correction[wrapper], dict):
            patch = correction[wrapper]
            break
    if not isinstance(patch, dict):
        raise FreightDomainError("INVALID_CORRECTION", "Correction payload must contain basis fields")
    merged = dict(old_basis)
    merged.update(patch)
    return merged


class QuoteIntakeService:
    """Persistent quote ledger with pinning, retry and version-audit queries."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self.storage = engine.storage
        self.coordinator = engine.switch_coordinator
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self.storage.write_tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bid_quotes (
                    quote_id TEXT PRIMARY KEY,
                    sample_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL DEFAULT 1,
                    basis_json TEXT NOT NULL,
                    pinned_edition_id TEXT NOT NULL,
                    pinned_config_hash TEXT NOT NULL,
                    pinned_revision INTEGER NOT NULL,
                    latest_result_json TEXT,
                    error TEXT,
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quote_attempts (
                    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    quote_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    basis_json TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_quote_attempts_quote ON quote_attempts(quote_id, attempt)"
            )

    # ------------------------------------------------------------------
    # Acceptance
    # ------------------------------------------------------------------
    def accept(
        self,
        basis: dict[str, Any],
        quote_id: str | None = None,
        accepted_at_utc: str | None = None,
    ) -> QuoteTicket:
        if not isinstance(basis, dict):
            raise FreightDomainError("INVALID_QUOTE_BASIS", "Quote basis must be a JSON object")
        raw = dict(basis)
        sample_id = str(raw.get("sample_id") or f"Q-SAMPLE-{uuid.uuid4().hex[:10]}")
        raw["sample_id"] = sample_id
        if not str(raw.get("request_ts_utc") or "").strip():
            raise FreightDomainError(
                "INVALID_QUOTE_BASIS", "Quote basis requires request_ts_utc", {"sample_id": sample_id}
            )
        # Validate/normalize through the same snapshot contract as the pipeline.
        parse_basis(raw)
        qid = str(quote_id or raw.get("quote_id") or f"QUOTE-{sample_id}")
        now = accepted_at_utc or _now_iso()
        ticket = self.coordinator.pin_for_acceptance(qid, sample_id, accepted_at_utc=now)
        basis_text = json.dumps(raw, sort_keys=True, ensure_ascii=False)
        with self.storage.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO bid_quotes (
                    quote_id, sample_id, status, attempt, basis_json,
                    pinned_edition_id, pinned_config_hash, pinned_revision,
                    latest_result_json, error, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, NULL, NULL, ?, ?)
                ON CONFLICT(quote_id) DO UPDATE SET
                    sample_id = excluded.sample_id,
                    status = excluded.status,
                    basis_json = excluded.basis_json,
                    pinned_edition_id = excluded.pinned_edition_id,
                    pinned_config_hash = excluded.pinned_config_hash,
                    pinned_revision = excluded.pinned_revision,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    qid,
                    sample_id,
                    QUOTE_ACCEPTED,
                    basis_text,
                    ticket.pinned_edition_id,
                    ticket.pinned_config_hash,
                    ticket.pinned_revision,
                    now,
                    now,
                ),
            )
        return ticket

    # ------------------------------------------------------------------
    # Processing / retry
    # ------------------------------------------------------------------
    def process(self, quote_id: str) -> dict[str, Any]:
        row = self._fetch_row(quote_id)
        if row is None:
            raise FreightDomainError("QUOTE_NOT_FOUND", f"Unknown quote_id: {quote_id}")
        attempt = int(row["attempt"])
        basis = json.loads(str(row["basis_json"]))
        edition = self._engine.registry.get_edition(str(row["pinned_edition_id"]))

        self._update_status(quote_id, QUOTE_PROCESSING, error=None)
        try:
            result = self._engine.assemble_bid_requests(
                request_id=quote_id,
                raw_snapshots=[basis],
                edition=edition,
            )
        except Exception as exc:
            self._update_status(
                quote_id,
                QUOTE_FAILED,
                error=f"{type(exc).__name__}: {exc}",
            )
            self.coordinator.complete_pin(quote_id)
            raise

        result_payload = json.dumps(result, sort_keys=True, ensure_ascii=False)
        now = _now_iso()
        with self.storage.write_tx() as conn:
            conn.execute(
                """
                UPDATE bid_quotes
                SET status = ?, attempt = ?, latest_result_json = ?, error = NULL, updated_at_utc = ?
                WHERE quote_id = ?
                """,
                (QUOTE_COMPLETED, attempt, result_payload, now, quote_id),
            )
            conn.execute(
                """
                INSERT INTO quote_attempts (
                    quote_id, attempt, basis_json, edition_id, config_hash,
                    result_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    quote_id,
                    attempt,
                    json.dumps(basis, sort_keys=True, ensure_ascii=False),
                    edition.edition_id,
                    edition.config_hash,
                    result_payload,
                    now,
                ),
            )
        self.coordinator.complete_pin(quote_id)
        return {
            "quote_id": quote_id,
            "attempt": attempt,
            "ticket": {
                "quote_id": quote_id,
                "sample_id": str(row["sample_id"]),
                "pinned_edition_id": str(row["pinned_edition_id"]),
                "pinned_config_hash": str(row["pinned_config_hash"]),
                "pinned_revision": int(row["pinned_revision"]),
                "policy": "PIN_EDITION_AT_ACCEPT",
            },
            "status": QUOTE_COMPLETED,
            "result": result,
        }

    def submit(self, basis: dict[str, Any], quote_id: str | None = None) -> dict[str, Any]:
        ticket = self.accept(basis, quote_id=quote_id)
        return self.process(ticket.quote_id)

    def correct_and_retry(
        self, quote_id: str, correction: dict[str, Any]
    ) -> dict[str, Any]:
        """Apply a late basis correction and synchronously re-run cold-start + features."""
        row = self._fetch_row(quote_id)
        if row is None:
            raise FreightDomainError("QUOTE_NOT_FOUND", f"Unknown quote_id: {quote_id}")
        old_basis = json.loads(str(row["basis_json"]))
        new_basis = merge_correction(old_basis, correction)
        # Fail fast on an invalid corrected basis before bumping the attempt.
        parse_basis(new_basis)
        new_attempt = int(row["attempt"]) + 1
        now = _now_iso()
        with self.storage.write_tx() as conn:
            conn.execute(
                """
                UPDATE bid_quotes
                SET basis_json = ?, attempt = ?, status = ?, error = NULL, updated_at_utc = ?
                WHERE quote_id = ?
                """,
                (
                    json.dumps(new_basis, sort_keys=True, ensure_ascii=False),
                    new_attempt,
                    QUOTE_RETRYING,
                    now,
                    quote_id,
                ),
            )
        return self.process(quote_id)

    # ------------------------------------------------------------------
    # Queries / audit
    # ------------------------------------------------------------------
    def get_quote(self, quote_id: str) -> QuoteRecord | None:
        row = self._fetch_row(quote_id)
        if row is None:
            return None
        history = self._fetch_attempts(quote_id)
        ticket = QuoteTicket(
            quote_id=row["quote_id"],
            sample_id=row["sample_id"],
            accepted_at_utc=row["created_at_utc"],
            pinned_edition_id=row["pinned_edition_id"],
            pinned_config_hash=row["pinned_config_hash"],
            pinned_revision=int(row["pinned_revision"]),
            status=str(row["status"]),
            attempt=int(row["attempt"]),
        )
        latest = json.loads(str(row["latest_result_json"])) if row["latest_result_json"] else None
        return QuoteRecord(
            quote_id=row["quote_id"],
            sample_id=row["sample_id"],
            status=str(row["status"]),
            attempt=int(row["attempt"]),
            basis=json.loads(str(row["basis_json"])),
            ticket=ticket,
            latest_result=latest,
            error=row["error"],
            created_at_utc=str(row["created_at_utc"]),
            updated_at_utc=str(row["updated_at_utc"]),
            history=tuple(history),
        )

    def list_quotes(self, limit: int = 100, status: str | None = None) -> list[QuoteRecord]:
        safe = max(1, min(int(limit), 500))
        with self.storage.read_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT quote_id FROM bid_quotes WHERE status = ? ORDER BY updated_at_utc DESC LIMIT ?",
                    (status, safe),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT quote_id FROM bid_quotes ORDER BY updated_at_utc DESC LIMIT ?",
                    (safe,),
                ).fetchall()
        records = [self.get_quote(str(r["quote_id"])) for r in rows]
        return [r for r in records if r is not None]

    # Alternate naming aliases.
    add_quote = submit
    create_quote = submit
    retry = correct_and_retry
    correct_retry = correct_and_retry

    def audit_forbidden_versions(
        self,
        forbidden_edition_ids: Sequence[str] | None = None,
        forbidden_config_hashes: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Scan quote ledger and feature journal for references to aborted versions."""
        ed_set = {str(x) for x in (forbidden_edition_ids or [])}
        hash_set = {str(x) for x in (forbidden_config_hashes or [])}
        quote_violations: list[dict[str, Any]] = []
        log_violations: list[dict[str, Any]] = []
        checked_quotes = 0
        with self.storage.read_conn() as conn:
            qrows = conn.execute(
                "SELECT quote_id, sample_id, status, attempt, pinned_edition_id, pinned_config_hash, updated_at_utc "
                "FROM bid_quotes"
            ).fetchall()
            for r in qrows:
                checked_quotes += 1
                if r["pinned_edition_id"] in ed_set or r["pinned_config_hash"] in hash_set:
                    quote_violations.append(dict(r))
            lrows = conn.execute(
                "SELECT audit_id, request_id, edition_id, config_hash, status_code, created_at_utc "
                "FROM haul_audit_log"
            ).fetchall()
            for r in lrows:
                if r["edition_id"] in ed_set or r["config_hash"] in hash_set:
                    log_violations.append(dict(r))
        return {
            "forbidden_edition_ids": sorted(ed_set),
            "forbidden_config_hashes": sorted(hash_set),
            "checked_quotes": checked_quotes,
            "checked_journal_rows": len(lrows),
            "quote_violations": quote_violations,
            "journal_violations": log_violations,
            "clean": not quote_violations and not log_violations,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _fetch_row(self, quote_id: str) -> Any:
        with self.storage.read_conn() as conn:
            return conn.execute(
                "SELECT * FROM bid_quotes WHERE quote_id = ?", (quote_id,)
            ).fetchone()

    def _fetch_attempts(self, quote_id: str) -> list[dict[str, Any]]:
        with self.storage.read_conn() as conn:
            rows = conn.execute(
                "SELECT attempt, edition_id, config_hash, created_at_utc, "
                "length(result_json) AS result_bytes FROM quote_attempts "
                "WHERE quote_id = ? ORDER BY attempt ASC",
                (quote_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _update_status(self, quote_id: str, status: str, error: str | None = None) -> None:
        with self.storage.write_tx() as conn:
            conn.execute(
                "UPDATE bid_quotes SET status = ?, error = ?, updated_at_utc = ? WHERE quote_id = ?",
                (status, error, _now_iso(), quote_id),
            )
