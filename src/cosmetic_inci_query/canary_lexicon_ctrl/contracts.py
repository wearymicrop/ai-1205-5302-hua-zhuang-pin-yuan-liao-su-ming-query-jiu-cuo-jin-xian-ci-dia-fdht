"""Data contracts for canary banlist lexicon edition control."""

from __future__ import annotations

from dataclasses import dataclass

from cosmetic_inci_query.core.rule_conflict_contract import RuleConflict


class StaleEditionError(Exception):
    """Raised when an optimistic version check fails during edition switch."""

    def __init__(self, edition_id: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            f"Stale lexicon edition switch for '{edition_id}': expected={expected_version}, actual={actual_version}"
        )
        self.code = "STALE_EDITION_CONFLICT"
        self.edition_id = edition_id
        self.expected_version = expected_version
        self.actual_version = actual_version


class ReleaseGateError(Exception):
    """Raised when an edition with release-blocking rule conflicts is cut over."""

    def __init__(
        self,
        edition_id: str,
        conflicts: tuple[RuleConflict, ...],
        blocking_conflict_ids: list[str],
    ) -> None:
        super().__init__(
            f"Edition '{edition_id}' blocked by contradictory rule clauses: {sorted(blocking_conflict_ids)}"
        )
        self.code = "RULE_CONFLICT_RELEASE_BLOCKED"
        self.edition_id = edition_id
        self.conflicts = conflicts
        self.blocking_conflict_ids = tuple(sorted(blocking_conflict_ids))


@dataclass(frozen=True)
class LexiconEdition:
    """Persisted metadata of a cosmetic banlist lexicon edition."""

    edition_id: str
    version: int
    status: str  # "DRAFT" | "CANARY" | "ACTIVE" | "RETIRED" | "ROLLED_BACK"
    canary_bps: int
    snapshot_digest: str
    description: str
    updated_at: str


@dataclass(frozen=True)
class CanarySplitPolicy:
    """Traffic allocation rule for deterministic canary bucket routing."""

    salt: str = "cosmetic-inci-canary-v1"
    allow_force_header: bool = True
    max_canary_bps: int = 10000


@dataclass(frozen=True)
class SwitchDecision:
    """Routing verdict selecting either canary or stable active lexicon edition."""

    formulator_id: str
    channel: str
    bucket_bps: int
    selected_edition_id: str
    selected_status: str
    selected_digest: str
    is_canary: bool
    reason: str
