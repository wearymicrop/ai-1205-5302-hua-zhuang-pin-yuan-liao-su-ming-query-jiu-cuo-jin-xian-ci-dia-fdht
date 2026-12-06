"""Service facade for optimistic-locked canary lexicon activation and routing."""

from __future__ import annotations

from typing import Any

from cosmetic_inci_query.canary_lexicon_ctrl.canary_router import (
    select_edition_for_request,
    validate_transition,
)
from cosmetic_inci_query.canary_lexicon_ctrl.contracts import (
    CanarySplitPolicy,
    LexiconEdition,
    StaleEditionError,
    SwitchDecision,
)
from cosmetic_inci_query.core.lexicon_db import LexiconWALDatabase, OptimisticLockConflict


def _to_edition(row: dict[str, Any]) -> LexiconEdition:
    return LexiconEdition(
        edition_id=str(row["edition_id"]),
        version=int(row["version"]),
        status=str(row["status"]),
        canary_bps=int(row["canary_bps"]),
        snapshot_digest=str(row["snapshot_digest"]),
        description=str(row.get("description", "")),
        updated_at=str(row.get("updated_at", "")),
    )


class CanaryLexiconCtrlService:
    """Coordinate canary lexicon edition publishing, atomic cutover, and request routing."""

    def __init__(self, db: LexiconWALDatabase, policy: dict[str, Any] | None = None) -> None:
        self.db = db
        cfg = (policy or {}).get("canary_ctrl", {})
        self.default_canary_bps = int(cfg.get("default_canary_bps", 2500))
        self.split_policy = CanarySplitPolicy(
            salt=str(cfg.get("salt", "cosmetic-inci-canary-v1")),
            allow_force_header=bool(cfg.get("allow_force_header", True)),
        )

    def publish_edition(
        self,
        edition_id: str,
        rules: list[dict[str, Any]],
        status: str = "DRAFT",
        canary_bps: int = 0,
        description: str = "",
        expected_version: int | None = None,
        actor: str = "publisher",
    ) -> LexiconEdition:
        """Persist a lexicon edition and rules with optional optimistic version check."""
        try:
            meta = self.db.upsert_edition(
                edition_id=edition_id,
                status=status,
                canary_bps=canary_bps,
                rules=rules,
                description=description,
                expected_version=expected_version,
                actor=actor,
            )
        except OptimisticLockConflict as exc:
            raise StaleEditionError(exc.edition_id, exc.expected_version, exc.actual_version) from exc
        return _to_edition({**meta, "description": description})

    def activate_canary(
        self,
        edition_id: str,
        expected_version: int,
        canary_bps: int | None = None,
        actor: str = "release_mgr",
    ) -> LexiconEdition:
        """Atomically activate an edition into CANARY traffic splitting under optimistic locking."""
        row = self.db.get_edition(edition_id)
        if row is None:
            raise KeyError(f"Unknown edition_id: {edition_id}")
        validate_transition(str(row["status"]), "CANARY")
        bps = self.default_canary_bps if canary_bps is None else int(canary_bps)
        if bps < 0 or bps > 10000:
            raise ValueError(f"canary_bps out of [0, 10000]: {bps}")
        try:
            updated = self.db.update_edition_state(
                edition_id=edition_id,
                new_status="CANARY",
                canary_bps=bps,
                expected_version=expected_version,
                actor=actor,
            )
        except OptimisticLockConflict as exc:
            raise StaleEditionError(exc.edition_id, exc.expected_version, exc.actual_version) from exc
        return _to_edition({**row, **updated})

    def promote_to_active(
        self,
        edition_id: str,
        expected_version: int,
        actor: str = "release_mgr",
    ) -> LexiconEdition:
        """Atomically promote a CANARY or DRAFT edition to ACTIVE, retiring prior ACTIVE editions."""
        row = self.db.get_edition(edition_id)
        if row is None:
            raise KeyError(f"Unknown edition_id: {edition_id}")
        validate_transition(str(row["status"]), "ACTIVE")
        try:
            updated = self.db.update_edition_state(
                edition_id=edition_id,
                new_status="ACTIVE",
                canary_bps=0,
                expected_version=expected_version,
                actor=actor,
                demote_other_active=True,
            )
        except OptimisticLockConflict as exc:
            raise StaleEditionError(exc.edition_id, exc.expected_version, exc.actual_version) from exc
        return _to_edition({**row, **updated})

    def rollback_canary(
        self,
        edition_id: str,
        expected_version: int,
        actor: str = "release_mgr",
    ) -> LexiconEdition:
        """Roll back an active canary edition to ROLLED_BACK under optimistic locking."""
        row = self.db.get_edition(edition_id)
        if row is None:
            raise KeyError(f"Unknown edition_id: {edition_id}")
        validate_transition(str(row["status"]), "ROLLED_BACK")
        try:
            updated = self.db.update_edition_state(
                edition_id=edition_id,
                new_status="ROLLED_BACK",
                canary_bps=0,
                expected_version=expected_version,
                actor=actor,
            )
        except OptimisticLockConflict as exc:
            raise StaleEditionError(exc.edition_id, exc.expected_version, exc.actual_version) from exc
        return _to_edition({**row, **updated})

    def list_editions(self) -> list[LexiconEdition]:
        """Return all persisted lexicon editions."""
        return [_to_edition(row) for row in self.db.list_editions()]

    def route_edition(
        self,
        formulator_id: str,
        channel: str = "default",
        force_edition_id: str | None = None,
    ) -> SwitchDecision:
        """Route a formulator request to either CANARY or ACTIVE lexicon edition."""
        editions = self.list_editions()
        return select_edition_for_request(
            formulator_id=formulator_id,
            editions=editions,
            split_policy=self.split_policy,
            channel=channel,
            force_edition_id=force_edition_id,
        )
