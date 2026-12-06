"""Data contracts for persistent INCI audit receipts and propagation reconciliation."""

from __future__ import annotations

from dataclasses import dataclass, field

from cosmetic_inci_query.core.rule_conflict_contract import RuleConflict


@dataclass(frozen=True)
class PropagationTrace:
    """Cross-module version digest lineage captured during query execution."""

    routed_edition_id: str
    routed_digest: str
    snapshot_digest: str
    ticket_digest: str
    ranker_digest: str
    digests_aligned: bool


@dataclass(frozen=True)
class AuditReceipt:
    """Immutable audit receipt binding parsed spans, block ticket, and rewrite graph."""

    receipt_id: str
    query_id: str
    formulator_id: str
    raw_query: str
    product_type: str
    edition_id: str
    edition_digest: str
    verdict: str
    blocked_ingredients: tuple[str, ...]
    exceeded_ingredients: tuple[str, ...]
    top_rewrite_tokens: tuple[str, ...]
    cache_hit: bool
    propagation: PropagationTrace
    payload_sha256: str
    diagnostics: tuple[str, ...] = field(default_factory=tuple)
    conflict_level: str = ""
    release_blocked: bool = False
    rule_conflicts: tuple[RuleConflict, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ReconcileSummary:
    """Batch reconciliation result over persisted audit receipts in SQLite WAL."""

    total_receipts: int
    blocked_count: int
    exceeded_count: int
    passed_count: int
    digest_mismatch_count: int
    edition_distribution: dict[str, int]
    integrity_ok: bool
