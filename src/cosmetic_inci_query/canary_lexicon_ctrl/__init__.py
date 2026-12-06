"""Canary lexicon edition control and deterministic traffic routing subpackage."""

from cosmetic_inci_query.canary_lexicon_ctrl.contracts import (
    CanarySplitPolicy,
    LexiconEdition,
    ReleaseGateError,
    StaleEditionError,
    SwitchDecision,
)
from cosmetic_inci_query.canary_lexicon_ctrl.service import CanaryLexiconCtrlService

__all__ = [
    "CanaryLexiconCtrlService",
    "CanarySplitPolicy",
    "LexiconEdition",
    "ReleaseGateError",
    "StaleEditionError",
    "SwitchDecision",
]
