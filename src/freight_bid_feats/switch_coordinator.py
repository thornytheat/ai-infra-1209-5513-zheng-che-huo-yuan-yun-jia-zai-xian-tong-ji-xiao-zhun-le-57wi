"""Compatibility shim for the guarded schema version-switch coordinator."""

from __future__ import annotations

from freight_bid_feats.version_switch.coordinator import (
    EditionSwitchCoordinator,
    EditionSwitchInjectedFailure,
)

# Aliases for the switch-adjudication component.
VersionSwitchCoordinator = EditionSwitchCoordinator
SchemaSwitchCoordinator = EditionSwitchCoordinator
SwitchCoordinator = EditionSwitchCoordinator

__all__ = [
    "EditionSwitchCoordinator",
    "VersionSwitchCoordinator",
    "SchemaSwitchCoordinator",
    "SwitchCoordinator",
    "EditionSwitchInjectedFailure",
]
