"""Service facade for priority-ordered cosmetic ingredient dosage and banlist guard."""

from __future__ import annotations

from typing import Any

from cosmetic_inci_query.alias_equiv_solver.contracts import CanonicalMapping
from cosmetic_inci_query.banlist_vocab_store.contracts import BanlistSnapshot, IngredientRule, RuleConflict
from cosmetic_inci_query.banlist_vocab_store.service import BanlistVocabStoreService
from cosmetic_inci_query.restricted_dose_guard.contracts import BlockTicket, DoseCheckItem, GuardVerdict
from cosmetic_inci_query.restricted_dose_guard.priority_resolver import (
    check_synergy_groups,
    highest_conflict_level,
    is_release_blocked,
    resolve_ingredient_rules,
    worst_verdict,
)


class RestrictedDoseGuardService:
    """Evaluate resolved INCI ingredients against versioned banlist snapshots."""

    def __init__(
        self,
        vocab_store: BanlistVocabStoreService | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.vocab_store = vocab_store
        cfg = (policy or {}).get("dose_guard", {})
        self.near_limit_ratio = float(cfg.get("near_limit_ratio", 0.85))
        self.synergy_caps = {
            str(k).upper(): float(v)
            for k, v in dict(cfg.get("synergy_groups", {"SALICYLATES": 2.0, "PARABENS": 0.8})).items()
        }

    def evaluate_items(
        self,
        items: list[DoseCheckItem],
        snapshot: BanlistSnapshot,
        product_type: str = "leave_on",
        ticket_id: str = "TKT-001",
    ) -> BlockTicket:
        """Evaluate candidate ingredients against snapshot rules with deterministic conflict ordering."""
        snapshot_conflicts: tuple[RuleConflict, ...] = snapshot.conflicts
        verdicts: list[GuardVerdict] = []
        for item in items:
            if self.vocab_store is not None:
                cand_rules = self.vocab_store.lookup_rules(snapshot, item.canonical_inci, item.primary_cas)
            else:
                seen: dict[str, IngredientRule] = {}
                for r in snapshot.by_inci.get(item.canonical_inci, ()):
                    seen[r.rule_id] = r
                if item.primary_cas:
                    for r in snapshot.by_cas.get(item.primary_cas, ()):
                        seen[r.rule_id] = r
                cand_rules = [seen[k] for k in sorted(seen)]
            verdicts.append(
                resolve_ingredient_rules(
                    item=item,
                    candidate_rules=cand_rules,
                    product_type=product_type,
                    near_limit_ratio=self.near_limit_ratio,
                    snapshot_conflicts=snapshot_conflicts,
                )
            )

        synergy_violations = check_synergy_groups(items, snapshot, product_type, self.synergy_caps)
        all_outcomes = [v.verdict for v in verdicts]
        if synergy_violations:
            all_outcomes.append("DOSAGE_EXCEEDED")
        overall = worst_verdict(all_outcomes)

        blocked = tuple(sorted({v.canonical_inci for v in verdicts if v.verdict == "BLOCKED"}))
        exceeded = tuple(sorted({v.canonical_inci for v in verdicts if v.verdict == "DOSAGE_EXCEEDED"}))
        reason_codes = tuple(sorted({v.reason_code for v in verdicts} | set(synergy_violations)))

        # Carry the edition-wide graded conflicts so review, ranking and receipts
        # reconcile against the exact same contradiction set and release decision.
        ticket_conflicts: tuple[RuleConflict, ...] = tuple(
            sorted(
                {c.conflict_id: c for c in snapshot_conflicts}.values(),
                key=lambda c: c.conflict_id,
            )
        )
        return BlockTicket(
            ticket_id=ticket_id,
            edition_id=snapshot.edition_id,
            edition_digest=snapshot.snapshot_digest,
            product_type=product_type,
            overall_verdict=overall,
            blocked_ingredients=blocked,
            exceeded_ingredients=exceeded,
            synergy_violations=tuple(synergy_violations),
            item_verdicts=tuple(verdicts),
            reason_codes=reason_codes,
            rule_conflicts=ticket_conflicts,
            conflict_level=highest_conflict_level(ticket_conflicts),
            release_blocked=is_release_blocked(ticket_conflicts),
        )

    def evaluate_mappings(
        self,
        mappings: list[CanonicalMapping],
        snapshot: BanlistSnapshot,
        product_type: str = "leave_on",
        ticket_id: str = "TKT-001",
    ) -> BlockTicket:
        """Convert CanonicalMapping records from AliasEquivSolverService and evaluate guard rules."""
        items = [
            DoseCheckItem(
                span_id=m.span_id,
                canonical_inci=m.canonical_inci,
                primary_cas=m.primary_cas,
                percent_ww=m.percent_ww,
            )
            for m in mappings
        ]
        return self.evaluate_items(items=items, snapshot=snapshot, product_type=product_type, ticket_id=ticket_id)
