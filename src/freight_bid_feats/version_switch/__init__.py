"""Concurrent schema version switch coordination with in-flight pin adjudication."""

from freight_bid_feats.version_switch.coordinator import (
    EditionSwitchCoordinator,
    EditionSwitchInjectedFailure,
)

__all__ = [
    "EditionSwitchCoordinator",
    "EditionSwitchInjectedFailure",
]
