"""Data contracts for versioned cosmetic prohibited and restricted ingredient rules."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from cosmetic_inci_query.core.rule_conflict_contract import RuleConflict

__all__ = [
    "BanTier",
    "BanlistSnapshot",
    "EditionDiffSummary",
    "IngredientRule",
    "RuleConflict",
    "ScopeLimitChange",
    "TierGradeChange",
    "TIER_SEVERITY_RANK",
]


class BanTier(str, Enum):
    """Regulatory classification tier for cosmetic ingredients."""

    PROHIBITED = "PROHIBITED"
    RESTRICTED = "RESTRICTED"
    CONDITIONAL_ALLOWED = "CONDITIONAL_ALLOWED"


# Severity ordering used for conflict grading and edition diffing.
# A lower rank means a stricter / more severe regulatory tier.
TIER_SEVERITY_RANK: dict["BanTier", int] = {
    BanTier.PROHIBITED: 0,
    BanTier.RESTRICTED: 1,
    BanTier.CONDITIONAL_ALLOWED: 2,
}


@dataclass(frozen=True)
class IngredientRule:
    """Single regulatory constraint bound to an INCI name and optional CAS.

    ``exemption_scope`` is the ONLY mechanism that may relax a global PROHIBITED
    rule for a specific dosage form. It names the product_scope (e.g. "rinse_off")
    in which this rule acts as an explicit regulatory exemption. An empty string
    means the rule is a normal constraint and can never override a stricter tier.
    """

    rule_id: str
    inci_name: str
    cas: str
    tier: BanTier
    product_scope: str  # "ALL" | "leave_on" | "rinse_off"
    max_percent: float
    synergy_group: str
    regulatory_priority: int
    reason: str
    exemption_scope: str = ""  # "" | "ALL" | "leave_on" | "rinse_off"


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
    conflicts: tuple[RuleConflict, ...] = field(default_factory=tuple)
    has_blocking_conflict: bool = False


@dataclass(frozen=True)
class ScopeLimitChange:
    """Per-dosage-form concentration limit movement for one raw material rule."""

    rule_id: str
    inci_name: str
    product_scope: str
    base_max_percent: float
    target_max_percent: float
    direction: str  # "TIGHTENED" | "RELAXED"


@dataclass(frozen=True)
class TierGradeChange:
    """Raw-material regulatory tier (severity grade) movement between editions."""

    inci_name: str
    cas: str
    rule_id: str
    base_tier: str
    target_tier: str
    direction: str  # "UPGRADED" (stricter) | "DOWNGRADED" (relaxed)


@dataclass(frozen=True)
class EditionDiffSummary:
    """Structural diff between two lexicon editions for canary audit."""

    base_edition_id: str
    target_edition_id: str
    added_rules: tuple[str, ...]
    removed_rules: tuple[str, ...]
    tightened_limits: tuple[str, ...]
    relaxed_limits: tuple[str, ...]
    scope_limit_changes: tuple[ScopeLimitChange, ...] = field(default_factory=tuple)
    tier_grade_changes: tuple[TierGradeChange, ...] = field(default_factory=tuple)
