"""SQLite WAL storage, atomic JSON snapshot IO, and domain errors for freight_bid_feats."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class FreightDomainError(Exception):
    """Structured exception carrying machine-readable diagnostic code and context."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def as_payload(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "detail": self.detail,
        }


def canonical_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over JSON-serializable metadata."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def read_json_file(path: str | Path) -> Any:
    """Read UTF-8 JSON file with explicit error conversion."""
    target = Path(path)
    if not target.is_file():
        raise FreightDomainError("CONFIG_MISSING", f"JSON file not found: {target}")
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FreightDomainError("JSON_CORRUPT", f"Failed to parse JSON {target}: {exc}") from exc


def write_json_atomic(path: str | Path, payload: Any) -> Path:
    """Persist JSON atomically via temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".freight_tmp_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


class FreightSqliteStorage:
    """WAL-enabled SQLite connection manager with explicit IMMEDIATE transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_pragmas_and_tables()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_pragmas_and_tables(self) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_editions (
                    edition_id TEXT PRIMARY KEY,
                    revision_num INTEGER NOT NULL,
                    valid_from_utc TEXT NOT NULL,
                    valid_until_utc TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    spec_json TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    updated_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_cursor (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    active_edition_id TEXT NOT NULL,
                    revision_num INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lane_priors (
                    scope_level TEXT NOT NULL,
                    scope_key TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    stats_json TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    PRIMARY KEY (scope_level, scope_key, config_hash)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS haul_audit_log (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    frame_digest TEXT NOT NULL,
                    batch_size INTEGER NOT NULL,
                    fallback_count INTEGER NOT NULL,
                    leakage_rejected INTEGER NOT NULL,
                    status_code TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_connection()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._open_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def wal_mode_status(self) -> str:
        with self.read_conn() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"
