"""Service facade for haul_schema_registry with downstream invalidation notifications."""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from freight_bid_feats.core.freight_store import FreightSqliteStorage
from freight_bid_feats.haul_schema_registry.contracts import (
    FeatureSchemaEdition,
    SchemaCursor,
    SchemaPublishRequest,
)
from freight_bid_feats.haul_schema_registry.edition_store import SchemaEditionRepository


class HaulSchemaRegistryService:
    """Coordinates schema edition publishing, window lookup, rollback, and observer invalidation."""

    def __init__(self, storage: FreightSqliteStorage, snapshot_path: str | Path | None = None) -> None:
        self._repo = SchemaEditionRepository(storage, snapshot_path=snapshot_path)
        self._listeners: list[Callable[[FeatureSchemaEdition], None]] = []

    def register_invalidation_hook(self, callback: Callable[[FeatureSchemaEdition], None]) -> None:
        """Register downstream module cache invalidation callback invoked on schema changes."""
        self._listeners.append(callback)

    def _notify_listeners(self, edition: FeatureSchemaEdition) -> None:
        for callback in self._listeners:
            callback(edition)

    def ensure_default_edition(self, default_req: SchemaPublishRequest) -> FeatureSchemaEdition:
        cursor = self._repo.get_cursor()
        if cursor is not None:
            return self._repo.get_active_edition()
        edition, _ = self._repo.publish_with_cas(default_req)
        self._notify_listeners(edition)
        return edition

    def publish_edition(self, req: SchemaPublishRequest) -> dict[str, object]:
        edition, overlap_conflicts = self._repo.publish_with_cas(req)
        self._notify_listeners(edition)
        return {
            "edition": edition,
            "overlap_conflicts": overlap_conflicts,
            "config_hash": edition.config_hash,
            "revision_num": edition.revision_num,
        }

    def rollback_to_edition(self, edition_id: str, expected_revision: int) -> FeatureSchemaEdition:
        edition = self._repo.activate_existing(edition_id=edition_id, expected_revision=expected_revision)
        self._notify_listeners(edition)
        return edition

    def current_edition(self) -> FeatureSchemaEdition:
        return self._repo.get_active_edition()

    def get_edition(self, edition_id: str) -> FeatureSchemaEdition:
        """Fetch a persisted edition by id, including editions that were rolled back."""
        return self._repo.get_edition_by_id(edition_id)

    def current_cursor(self) -> SchemaCursor | None:
        return self._repo.get_cursor()

    def edition_at(self, instant_utc: str) -> FeatureSchemaEdition:
        return self._repo.find_edition_for_instant(instant_utc)

    def list_editions(self) -> list[FeatureSchemaEdition]:
        return self._repo.list_all()
