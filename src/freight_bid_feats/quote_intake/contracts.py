"""Contracts for accepted bid quotes, edition pinning and late-basis correction retries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

QUOTE_ACCEPTED = "ACCEPTED"
QUOTE_PROCESSING = "PROCESSING"
QUOTE_COMPLETED = "COMPLETED"
QUOTE_FAILED = "FAILED"
QUOTE_RETRYING = "RETRYING"

# The adjudicated policy for switch windows: a quote is pinned to the edition
# that is committed/active at acceptance time and finishes under that immutable
# edition even if a switch commits or rolls back while it is in flight.
SWITCH_POLICY_PIN_AT_ACCEPT = "PIN_EDITION_AT_ACCEPT"


@dataclass(frozen=True)
class QuoteTicket:
    """Acceptance receipt carrying the immutable schema edition pin."""

    quote_id: str
    sample_id: str
    accepted_at_utc: str
    pinned_edition_id: str
    pinned_config_hash: str
    pinned_revision: int
    policy: str = SWITCH_POLICY_PIN_AT_ACCEPT
    status: str = QUOTE_ACCEPTED
    attempt: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "quote_id": self.quote_id,
            "sample_id": self.sample_id,
            "accepted_at_utc": self.accepted_at_utc,
            "pinned_edition_id": self.pinned_edition_id,
            "pinned_config_hash": self.pinned_config_hash,
            "pinned_revision": self.pinned_revision,
            "policy": self.policy,
            "status": self.status,
            "attempt": self.attempt,
        }


@dataclass(frozen=True)
class QuoteRecord:
    """Persisted quote row with its latest synchronously-updated result."""

    quote_id: str
    sample_id: str
    status: str
    attempt: int
    basis: dict[str, Any]
    ticket: QuoteTicket
    latest_result: dict[str, Any] | None = None
    error: str | None = None
    created_at_utc: str = ""
    updated_at_utc: str = ""
    history: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "quote_id": self.quote_id,
            "sample_id": self.sample_id,
            "status": self.status,
            "attempt": self.attempt,
            "basis": self.basis,
            "ticket": self.ticket.to_dict(),
            "latest_result": self.latest_result,
            "error": self.error,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "attempt_history": list(self.history),
        }
