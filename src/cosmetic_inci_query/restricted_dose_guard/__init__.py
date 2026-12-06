"""Priority-ordered cosmetic dose limit guard and blocking ticket generator."""

from cosmetic_inci_query.restricted_dose_guard.contracts import (
    BlockTicket,
    DoseCheckItem,
    GuardVerdict,
    RuleDecision,
)
from cosmetic_inci_query.restricted_dose_guard.service import RestrictedDoseGuardService

__all__ = [
    "BlockTicket",
    "DoseCheckItem",
    "GuardVerdict",
    "RestrictedDoseGuardService",
    "RuleDecision",
]
