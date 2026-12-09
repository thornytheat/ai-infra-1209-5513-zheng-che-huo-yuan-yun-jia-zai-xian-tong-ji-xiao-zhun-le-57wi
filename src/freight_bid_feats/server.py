"""Standard-library ThreadingHTTPServer API for freight_bid_feats."""

from __future__ import annotations

import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from freight_bid_feats import FreightFeatureEngine
from freight_bid_feats.core.freight_store import FreightDomainError
from freight_bid_feats.haul_schema_registry import SchemaPublishRequest
from freight_bid_feats.lane_feature_bridge import LegacyHaulSnapshot

ROUTE_CATALOG = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness and SQLite WAL status"},
    {"method": "GET", "path": "/routes", "summary": "Registered JSON API endpoints"},
    {"method": "GET", "path": "/v1/schemas", "summary": "List active cursor and schema editions"},
    {"method": "POST", "path": "/v1/schemas/publish", "summary": "Publish schema edition under CAS lock"},
    {"method": "POST", "path": "/v1/features/bridge", "summary": "Bridge v1 haulage snapshot to active schema"},
    {"method": "POST", "path": "/v1/features/assemble", "summary": "Assemble full pit-guarded bid feature frame"},
    {"method": "POST", "path": "/v1/drift/evaluate", "summary": "Compute Welford stats and toll PSI drift"},
    {"method": "GET", "path": "/v1/journal/records", "summary": "Inspect persisted lineage journal entries"},
]


class FreightHttpDaemon(ThreadingHTTPServer):
    """HTTP daemon bound to an initialized FreightFeatureEngine."""

    def __init__(self, server_address: tuple[str, int], engine: FreightFeatureEngine) -> None:
        self.engine = engine
        super().__init__(server_address, FreightRequestHandler)


class FreightRequestHandler(BaseHTTPRequestHandler):
    """Dispatches freight feature JSON endpoints without external frameworks."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def engine(self) -> FreightFeatureEngine:
        return self.server.engine  # type: ignore[attr-defined]

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FreightDomainError("MALFORMED_JSON", f"Invalid JSON request body: {exc}") from exc
        if not isinstance(data, dict):
            raise FreightDomainError("MALFORMED_JSON", "Request body must be a JSON object")
        return data

    def _handle_get_healthz(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        cursor = self.engine.registry.current_cursor()
        return HTTPStatus.OK, {
            "status": "ok",
            "service": "freight_bid_feats",
            "wal_mode": self.engine.storage.wal_mode_status(),
            "active_edition_id": cursor.active_edition_id if cursor else None,
            "config_hash": cursor.config_hash if cursor else None,
        }

    def _handle_get_routes(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        return HTTPStatus.OK, {"routes": ROUTE_CATALOG}

    def _handle_get_schemas(self, _query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        cursor = self.engine.registry.current_cursor()
        editions = [ed.to_dict() for ed in self.engine.registry.list_editions()]
        return HTTPStatus.OK, {
            "cursor": {
                "active_edition_id": cursor.active_edition_id,
                "revision_num": cursor.revision_num,
                "config_hash": cursor.config_hash,
                "updated_at_utc": cursor.updated_at_utc,
            }
            if cursor
            else None,
            "editions": editions,
        }

    def _handle_get_journal(self, query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        limit = int(query.get("limit", ["20"])[0])
        config_hash = query.get("config_hash", [None])[0]
        entries = [e.to_dict() for e in self.engine.journal.recent_entries(limit=limit, config_hash=config_hash)]
        return HTTPStatus.OK, {
            "entries": entries,
            "summary": self.engine.journal.summary().to_dict(),
        }

    def _handle_post_publish_schema(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        req = SchemaPublishRequest(
            edition_id=str(payload["edition_id"]),
            expected_revision=int(payload["expected_revision"]),
            valid_from_utc=str(payload["valid_from_utc"]),
            valid_until_utc=str(payload["valid_until_utc"]),
            corridor_bins=tuple(float(v) for v in payload["corridor_bins"]),
            tonnage_scale=float(payload["tonnage_scale"]),
            toll_multiplier=float(payload["toll_multiplier"]),
            ood_z_threshold=float(payload.get("ood_z_threshold", 3.2)),
            allow_overlap_override=bool(payload.get("allow_overlap_override", False)),
        )
        res = self.engine.publish_schema_edition(req, priors=payload.get("priors"))
        return HTTPStatus.OK, res

    def _handle_post_bridge(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        edition = self.engine.registry.current_edition()
        snap = LegacyHaulSnapshot.from_dict(payload)
        bridged = self.engine.bridge.bridge_one(snap, edition)
        return HTTPStatus.OK, {
            "bridged": bridged.to_dict(),
            "cache_stats": self.engine.bridge.cache_stats(),
        }

    def _handle_post_assemble(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        request_id = str(payload.get("request_id", "HTTP-REQ"))
        requests = payload.get("requests", [])
        pad_to = payload.get("pad_to_batch")
        instant_utc = payload.get("instant_utc")
        res = self.engine.assemble_bid_requests(
            request_id=request_id,
            raw_snapshots=requests,
            pad_to_batch=int(pad_to) if pad_to is not None else None,
            instant_utc=str(instant_utc) if instant_utc else None,
        )
        return HTTPStatus.OK, res

    def _handle_post_drift(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        res = self.engine.evaluate_toll_drift(
            feature_name=str(payload.get("feature_name", "toll_per_km")),
            baseline=payload.get("baseline", []),
            current=payload.get("current", []),
        )
        return HTTPStatus.OK, res.to_dict()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        routes: dict[str, Callable[[dict[str, list[str]]], tuple[int, dict[str, Any]]]] = {
            "/healthz": self._handle_get_healthz,
            "/routes": self._handle_get_routes,
            "/v1/schemas": self._handle_get_schemas,
            "/v1/journal/records": self._handle_get_journal,
        }
        handler = routes.get(parsed.path)
        if handler is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error_code": "NOT_FOUND", "path": parsed.path})
            return
        try:
            code, body = handler(query)
            self._send_json(code, body)
        except FreightDomainError as exc:
            self._send_json(HTTPStatus.CONFLICT if "CONFLICT" in exc.code or "OVERLAP" in exc.code else HTTPStatus.BAD_REQUEST, exc.as_payload())

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        routes: dict[str, Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]] = {
            "/v1/schemas/publish": self._handle_post_publish_schema,
            "/v1/features/bridge": self._handle_post_bridge,
            "/v1/features/assemble": self._handle_post_assemble,
            "/v1/drift/evaluate": self._handle_post_drift,
        }
        handler = routes.get(parsed.path)
        if handler is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error_code": "NOT_FOUND", "path": parsed.path})
            return
        try:
            payload = self._read_json_body()
            code, body = handler(payload)
            self._send_json(code, body)
        except FreightDomainError as exc:
            status = HTTPStatus.CONFLICT if ("CONFLICT" in exc.code or "OVERLAP" in exc.code) else HTTPStatus.BAD_REQUEST
            self._send_json(status, exc.as_payload())
        except (KeyError, TypeError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error_code": "INVALID_PAYLOAD", "message": str(exc)})


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | Path | None = None,
    config_path: str | Path | None = None,
) -> FreightHttpDaemon:
    resolved_db = Path(db_path) if db_path else Path(tempfile.gettempdir()) / "freight_bid_feats.sqlite3"
    engine = FreightFeatureEngine(db_path=resolved_db, config_path=config_path)
    return FreightHttpDaemon((host, port), engine)


def main() -> int:
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    db_path = os.environ.get("FREIGHT_DB_PATH")
    cfg_candidate = Path(__file__).resolve().parents[2] / "configs" / "freight_runtime.json"
    cfg_path = os.environ.get("FREIGHT_CONFIG_PATH") or (str(cfg_candidate) if cfg_candidate.is_file() else None)
    daemon = create_server(host=host, port=port, db_path=db_path, config_path=cfg_path)
    try:
        daemon.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        daemon.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
