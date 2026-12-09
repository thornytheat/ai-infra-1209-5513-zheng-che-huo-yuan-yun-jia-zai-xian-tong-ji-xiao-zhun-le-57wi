"""Compatibility shim for quote intake and late-basis correction retry."""

from __future__ import annotations

from freight_bid_feats.quote_intake.contracts import (
    QUOTE_ACCEPTED,
    QUOTE_COMPLETED,
    QUOTE_FAILED,
    QUOTE_PROCESSING,
    QUOTE_RETRYING,
    SWITCH_POLICY_PIN_AT_ACCEPT,
    QuoteRecord,
    QuoteTicket,
)
from freight_bid_feats.quote_intake.intake import QuoteIntakeService, merge_correction

# Aliases used by operational/verification callers.
QuoteService = QuoteIntakeService
BidQuoteService = QuoteIntakeService
LateQuoteRetryService = QuoteIntakeService

__all__ = [
    "QuoteIntakeService",
    "QuoteService",
    "BidQuoteService",
    "LateQuoteRetryService",
    "QuoteTicket",
    "QuoteRecord",
    "merge_correction",
    "SWITCH_POLICY_PIN_AT_ACCEPT",
    "QUOTE_ACCEPTED",
    "QUOTE_PROCESSING",
    "QUOTE_COMPLETED",
    "QUOTE_FAILED",
    "QUOTE_RETRYING",
]
