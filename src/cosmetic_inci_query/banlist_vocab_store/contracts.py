"""Data contracts for versioned cosmetic prohibited and restricted ingredient rules."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class BanTier(str, Enum):
    """Regulatory classification tier for cosmetic ingredients."""

    PROHIBITED = "PROHIBITED"
    RESTRICTED = "RESTRICTED"
    CONDITIONAL_ALLOWED = "CONDITIONAL_ALLOWED"


@dataclass(frozen=True)
class IngredientRule:
    """Single regulatory constraint bound to an INCI name and optional CAS."""

    rule_id: str
    inci_name: str
    cas: str
    tier: BanTier
    product_scope: str  # "ALL" | "leave_on" | "rinse_off"
    max_percent: float
    synergy_group: str
    regulatory_priority: int
    reason: str


@dataclass(frozen=True)
class BanlistSnapshot:
    """Immutable indexed rule snapshot bound to a specific lexicon edition digest."""

    edition_id: str
    version: int
    status: str
    snapshot_digest: str
    rules: tuple[IngredientRule, ...]
    by_inci: dict[str, tuple[IngredientRule, ...]] = field(default_factory=dict)
    by_cas: dict[str, tuple[IngredientRule, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class EditionDiffSummary:
    """Structural diff between two lexicon editions for canary audit."""

    base_edition_id: str
    target_edition_id: str
    added_rules: tuple[str, ...]
    removed_rules: tuple[str, ...]
    tightened_limits: tuple[str, ...]
    relaxed_limits: tuple[str, ...]
