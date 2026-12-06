"""Data contracts for priority-ordered ingredient blocking and dosage checks."""

from __future__ import annotations

from dataclasses import dataclass, field

from cosmetic_inci_query.banlist_vocab_store.contracts import RuleConflict


@dataclass(frozen=True)
class DoseCheckItem:
    """Single ingredient candidate with resolved INCI, CAS, and proposed concentration."""

    span_id: str
    canonical_inci: str
    primary_cas: str
    percent_ww: float | None


@dataclass(frozen=True)
class RuleDecision:
    """Evaluated outcome of one matching rule before priority resolution."""

    rule_id: str
    tier: str
    product_scope: str
    max_percent: float
    regulatory_priority: int
    priority_key: tuple[int, int, int, int, int, str]
    outcome: str  # "BLOCKED" | "DOSAGE_EXCEEDED" | "WARN_NEAR_LIMIT" | "PASS"
    reason_code: str
    detail: str
    is_exemption: bool = False


@dataclass(frozen=True)
class GuardVerdict:
    """Deterministic verdict for one ingredient after resolving rule conflicts."""

    span_id: str
    canonical_inci: str
    primary_cas: str
    percent_ww: float | None
    verdict: str  # "BLOCKED" | "DOSAGE_EXCEEDED" | "WARN_NEAR_LIMIT" | "PASS"
    winning_rule_id: str
    reason_code: str
    max_allowed_percent: float | None
    conflict_rules: tuple[RuleDecision, ...] = field(default_factory=tuple)
    has_rule_conflict: bool = False
    conflict_level: str = ""  # "" | "BLOCKER" | "MAJOR" | "MINOR"
    matched_conflicts: tuple[RuleConflict, ...] = field(default_factory=tuple)
    exemption_applied: bool = False


@dataclass(frozen=True)
class BlockTicket:
    """Aggregated formula guard ticket across individual ingredients and synergy groups."""

    ticket_id: str
    edition_id: str
    edition_digest: str
    product_type: str
    overall_verdict: str  # "BLOCKED" | "DOSAGE_EXCEEDED" | "WARN_NEAR_LIMIT" | "PASS"
    blocked_ingredients: tuple[str, ...]
    exceeded_ingredients: tuple[str, ...]
    synergy_violations: tuple[str, ...]
    item_verdicts: tuple[GuardVerdict, ...]
    reason_codes: tuple[str, ...]
    rule_conflicts: tuple[RuleConflict, ...] = field(default_factory=tuple)
    conflict_level: str = ""  # highest conflict level across the whole edition/ticket
    release_blocked: bool = False
