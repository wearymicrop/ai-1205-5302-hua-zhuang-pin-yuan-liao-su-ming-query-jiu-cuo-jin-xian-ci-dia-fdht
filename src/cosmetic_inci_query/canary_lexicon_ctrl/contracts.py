"""Data contracts for canary banlist lexicon edition control."""

from __future__ import annotations

from dataclasses import dataclass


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
