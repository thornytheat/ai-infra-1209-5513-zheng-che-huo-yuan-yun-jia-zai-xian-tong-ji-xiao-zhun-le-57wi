"""Concurrent schema edition switch coordination with pin-at-accept adjudication."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable

from freight_bid_feats.core.freight_store import FreightDomainError
from freight_bid_feats.haul_schema_registry.contracts import (
    FeatureSchemaEdition,
    SchemaPublishRequest,
)
from freight_bid_feats.quote_intake.contracts import (
    SWITCH_POLICY_PIN_AT_ACCEPT,
    QuoteTicket,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class EditionSwitchInjectedFailure(RuntimeError):
    """Fault injected after a candidate edition's cursor commit to exercise rollback."""

    def __init__(self, candidate_edition_id: str, candidate_config_hash: str) -> None:
        super().__init__(
            f"Injected post-commit switch failure for {candidate_edition_id} "
            f"({candidate_config_hash[:12]})"
        )
        self.candidate_edition_id = candidate_edition_id
        self.candidate_config_hash = candidate_config_hash


class EditionSwitchCoordinator:
    """Serializes switch attempts against quote acceptance and adjudicates in-flight quotes.

    Ruling (encoded here and enforced by ``QuoteIntakeService``):

    * Acceptance reads the committed active cursor while holding the switch gate,
      so it can never observe a candidate that later fails and rolls back.
    * Every accepted quote is pinned to that committed edition (id + hash +
      revision) and completes under the immutable edition spec, even if the
      switch commits or rolls back while the quote is in flight.
    * A switch that fails before commit leaves the cursor untouched (CAS /
      window rejection inside the registry transaction).
    * A switch that fails after commit (e.g. injected fault / listener error)
      is automatically rolled back to the previous cursor under CAS; the
      aborted edition is recorded and never appears in newly accepted quotes
      or their audit logs.
    """

    def __init__(self, registry: Any, storage: Any) -> None:
        self.registry = registry
        self.storage = storage
        self.gate = threading.RLock()
        self._condition = threading.Condition(self.gate)
        self.state = "IDLE"
        self.counters: dict[str, int] = {
            "quotes_accepted": 0,
            "quotes_completed": 0,
            "switch_attempts": 0,
            "switches_committed": 0,
            "switches_rejected": 0,
            "switches_failed_rolled_back": 0,
            "manual_rollbacks": 0,
        }
        self._pins: dict[str, dict[str, Any]] = {}
        self.aborted_editions: list[dict[str, Any]] = []
        self._fault_plan: dict[str, Any] | None = None
        self._ensure_table()
        # Single persistent fault listener; inert unless a plan is armed.
        self.registry.register_invalidation_hook(self._fault_listener)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _ensure_table(self) -> None:
        with self.storage.write_tx() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS edition_switch_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at_utc TEXT NOT NULL,
                    finished_at_utc TEXT NOT NULL,
                    candidate_edition_id TEXT NOT NULL,
                    candidate_config_hash TEXT NOT NULL,
                    from_edition_id TEXT,
                    from_config_hash TEXT,
                    state TEXT NOT NULL,
                    reason TEXT,
                    revision_num INTEGER
                )
                """
            )

    def _record_event(
        self,
        *,
        started_at: str,
        candidate: SchemaPublishRequest | FeatureSchemaEdition | None,
        candidate_edition_id: str,
        candidate_config_hash: str,
        previous: Any,
        state: str,
        reason: str | None,
        revision_num: int | None,
    ) -> int:
        finished = _now_iso()
        with self.storage.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO edition_switch_events (
                    started_at_utc, finished_at_utc, candidate_edition_id,
                    candidate_config_hash, from_edition_id, from_config_hash,
                    state, reason, revision_num
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    finished,
                    candidate_edition_id,
                    candidate_config_hash,
                    previous.active_edition_id if previous is not None else None,
                    previous.config_hash if previous is not None else None,
                    state,
                    reason,
                    revision_num,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_events(self, limit: int = 50) -> list[dict[str, Any]]:
        safe = max(1, min(int(limit), 500))
        with self.storage.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM edition_switch_events ORDER BY event_id DESC LIMIT ?",
                (safe,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Acceptance pinning
    # ------------------------------------------------------------------
    def pin_for_acceptance(
        self, quote_id: str, sample_id: str, accepted_at_utc: str | None = None
    ) -> QuoteTicket:
        """Read the committed active edition under the switch gate and pin it."""
        with self.gate:
            cursor = self.registry.current_cursor()
            if cursor is None:
                raise FreightDomainError("NO_ACTIVE_SCHEMA", "No active schema edition for quote acceptance")
            ticket = QuoteTicket(
                quote_id=quote_id,
                sample_id=sample_id,
                accepted_at_utc=accepted_at_utc or _now_iso(),
                pinned_edition_id=cursor.active_edition_id,
                pinned_config_hash=cursor.config_hash,
                pinned_revision=int(cursor.revision_num),
                policy=SWITCH_POLICY_PIN_AT_ACCEPT,
                status="ACCEPTED",
                attempt=1,
            )
            self._pins[quote_id] = {
                "quote_id": quote_id,
                "edition_id": ticket.pinned_edition_id,
                "config_hash": ticket.pinned_config_hash,
                "revision": ticket.pinned_revision,
                "accepted_at_utc": ticket.accepted_at_utc,
            }
            self.counters["quotes_accepted"] += 1
            return ticket

    def complete_pin(self, quote_id: str) -> None:
        with self.gate:
            self._pins.pop(quote_id, None)
            self.counters["quotes_completed"] += 1
            self._condition.notify_all()

    def in_flight_pins(self) -> dict[str, dict[str, Any]]:
        with self.gate:
            return dict(self._pins)

    def wait_drained(self, timeout: float | None = None) -> bool:
        """Wait until all accepted-and-uncompleted quotes finish their pinned run."""
        with self.gate:
            if not self._pins:
                return True
            return self._condition.wait_for(lambda: not self._pins, timeout=timeout)

    def status(self) -> dict[str, Any]:
        with self.gate:
            cursor = None
            try:
                cur = self.registry.current_cursor()
                cursor = cur.to_dict() if cur is not None and hasattr(cur, "to_dict") else (
                    {
                        "active_edition_id": cur.active_edition_id,
                        "revision_num": cur.revision_num,
                        "config_hash": cur.config_hash,
                        "updated_at_utc": cur.updated_at_utc,
                    }
                    if cur is not None
                    else None
                )
            except Exception:
                cursor = None
            return {
                "policy": SWITCH_POLICY_PIN_AT_ACCEPT,
                "state": self.state,
                "active_cursor": cursor,
                "in_flight_quotes": len(self._pins),
                "pinned_quote_ids": sorted(self._pins.keys()),
                "counters": dict(self.counters),
                "aborted_editions": [dict(a) for a in self.aborted_editions],
                "recent_events": self.list_events(limit=10),
            }

    # ------------------------------------------------------------------
    # Fault listener
    # ------------------------------------------------------------------
    def _fault_listener(self, edition: FeatureSchemaEdition) -> None:
        plan = self._fault_plan
        if plan is None:
            return
        if edition.config_hash == plan["candidate_config_hash"]:
            plan["committed_edition"] = edition
            raise EditionSwitchInjectedFailure(edition.edition_id, edition.config_hash)

    # ------------------------------------------------------------------
    # Switch orchestration
    # ------------------------------------------------------------------
    def switch_edition(
        self,
        req: SchemaPublishRequest,
        publisher: Callable[[SchemaPublishRequest, Any], dict[str, Any]] | None = None,
        priors: Sequence[dict[str, Any]] | None = None,
        fault: str | None = None,
    ) -> dict[str, Any]:
        """Run a guarded switch; recover (auto-rollback) on post-commit failure.

        ``publisher`` is normally the engine's hardened publish path which
        seeds candidate-hash priors before the cursor commit.
        """
        with self.gate:
            started_at = _now_iso()
            self.state = "SWITCHING"
            self.counters["switch_attempts"] += 1
            previous = self.registry.current_cursor()
            candidate_hash = req.compute_config_hash()
            self._fault_plan = (
                {
                    "candidate_config_hash": candidate_hash,
                    "candidate_edition_id": req.edition_id,
                    "committed_edition": None,
                }
                if fault == "post_commit"
                else None
            )
            try:
                try:
                    if publisher is not None:
                        res = publisher(req, priors)
                    else:
                        res = self.registry.publish_edition(req)
                    edition: FeatureSchemaEdition = res["edition"]  # type: ignore[assignment]
                except EditionSwitchInjectedFailure as injected:
                    return self._recover_after_post_commit_failure(
                        injected=injected,
                        plan=self._fault_plan or {},
                        previous=previous,
                        started_at=started_at,
                        candidate_req=req,
                    )
                except FreightDomainError as exc:
                    self.counters["switches_rejected"] += 1
                    self._record_event(
                        started_at=started_at,
                        candidate=req,
                        candidate_edition_id=req.edition_id,
                        candidate_config_hash=candidate_hash,
                        previous=previous,
                        state="REJECTED",
                        reason=f"{exc.code}: {exc.message}",
                        revision_num=None,
                    )
                    self.state = "IDLE"
                    raise

                self.counters["switches_committed"] += 1
                event_id = self._record_event(
                    started_at=started_at,
                    candidate=edition,
                    candidate_edition_id=edition.edition_id,
                    candidate_config_hash=edition.config_hash,
                    previous=previous,
                    state="COMMITTED",
                    reason=f"fault={fault}" if fault else None,
                    revision_num=edition.revision_num,
                )
                self.state = "IDLE"
                return {
                    "ok": True,
                    "rolled_back": False,
                    "event_id": event_id,
                    "edition": edition.to_dict(),
                    "previous_cursor": _cursor_dict(previous),
                    "policy": SWITCH_POLICY_PIN_AT_ACCEPT,
                }
            finally:
                self._fault_plan = None
                if self.state == "SWITCHING":
                    self.state = "IDLE"

    def _recover_after_post_commit_failure(
        self,
        *,
        injected: EditionSwitchInjectedFailure,
        plan: dict[str, Any],
        previous: Any,
        started_at: str,
        candidate_req: SchemaPublishRequest,
    ) -> dict[str, Any]:
        committed: FeatureSchemaEdition | None = plan.get("committed_edition")
        candidate_rev = committed.revision_num if committed is not None else (
            previous.revision_num + 1 if previous is not None else 1
        )
        restored = None
        rollback_error: str | None = None
        if previous is not None:
            try:
                restored = self.registry.rollback_to_edition(
                    previous.active_edition_id, expected_revision=candidate_rev
                )
            except FreightDomainError as exc:  # pragma: no cover - defensive
                rollback_error = f"{exc.code}: {exc.message}"
        aborted_record = {
            "edition_id": injected.candidate_edition_id,
            "config_hash": injected.candidate_config_hash,
            "revision_num": candidate_rev,
            "reason": "POST_COMMIT_FAILURE_AUTO_ROLLBACK",
            "restored_edition_id": previous.active_edition_id if previous else None,
            "restored_config_hash": previous.config_hash if previous else None,
            "rollback_error": rollback_error,
            "at_utc": _now_iso(),
        }
        self.aborted_editions.append(aborted_record)
        self.counters["switches_failed_rolled_back"] += 1
        event_id = self._record_event(
            started_at=started_at,
            candidate=candidate_req,
            candidate_edition_id=injected.candidate_edition_id,
            candidate_config_hash=injected.candidate_config_hash,
            previous=previous,
            state="FAILED_ROLLED_BACK",
            reason=rollback_error or injected.args[0],
            revision_num=candidate_rev,
        )
        self.state = "IDLE"
        return {
            "ok": False,
            "rolled_back": restored is not None and rollback_error is None,
            "event_id": event_id,
            "error_code": "SCHEMA_SWITCH_FAILED_ROLLED_BACK",
            "error_message": injected.args[0],
            "aborted_edition": aborted_record,
            "restored_edition": restored.to_dict() if restored is not None else None,
            "previous_cursor": _cursor_dict(previous),
            "rollback_error": rollback_error,
            "policy": SWITCH_POLICY_PIN_AT_ACCEPT,
        }

    def rollback(
        self, edition_id: str, expected_revision: int, reason: str | None = None
    ) -> dict[str, Any]:
        """Explicit guarded rollback to an existing edition."""
        with self.gate:
            started_at = _now_iso()
            previous = self.registry.current_cursor()
            edition = self.registry.rollback_to_edition(edition_id, expected_revision)
            self.counters["manual_rollbacks"] += 1
            event_id = self._record_event(
                started_at=started_at,
                candidate=edition,
                candidate_edition_id=edition.edition_id,
                candidate_config_hash=edition.config_hash,
                previous=previous,
                state="ROLLED_BACK",
                reason=reason,
                revision_num=edition.revision_num,
            )
            return {
                "ok": True,
                "rolled_back": True,
                "event_id": event_id,
                "edition": edition.to_dict(),
                "previous_cursor": _cursor_dict(previous),
            }

    # Alternate naming alias.
    switch = switch_edition


def _cursor_dict(cursor: Any) -> dict[str, Any] | None:
    if cursor is None:
        return None
    return {
        "active_edition_id": cursor.active_edition_id,
        "revision_num": cursor.revision_num,
        "config_hash": cursor.config_hash,
        "updated_at_utc": cursor.updated_at_utc,
    }
