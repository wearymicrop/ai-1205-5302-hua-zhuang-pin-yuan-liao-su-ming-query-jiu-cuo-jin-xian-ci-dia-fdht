"""Versioned cosmetic banlist vocabulary snapshot store subpackage.

The service class is imported lazily via ``__getattr__`` to avoid a package-load
cycle: ``BanlistVocabStoreService`` depends on the canary control service while
the canary release gate reuses this package's conflict-detection helpers.
"""

from cosmetic_inci_query.banlist_vocab_store.contracts import (
    BanTier,
    BanlistSnapshot,
    EditionDiffSummary,
    IngredientRule,
    RuleConflict,
    ScopeLimitChange,
    TierGradeChange,
)
from cosmetic_inci_query.banlist_vocab_store.rule_conflict import (
    detect_rule_conflicts,
    rule_is_exemption_for,
)

__all__ = [
    "BanTier",
    "BanlistSnapshot",
    "BanlistVocabStoreService",
    "EditionDiffSummary",
    "IngredientRule",
    "RuleConflict",
    "ScopeLimitChange",
    "TierGradeChange",
    "detect_rule_conflicts",
    "rule_is_exemption_for",
]


def __getattr__(name: str):
    if name == "BanlistVocabStoreService":
        from cosmetic_inci_query.banlist_vocab_store.service import BanlistVocabStoreService

        return BanlistVocabStoreService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
