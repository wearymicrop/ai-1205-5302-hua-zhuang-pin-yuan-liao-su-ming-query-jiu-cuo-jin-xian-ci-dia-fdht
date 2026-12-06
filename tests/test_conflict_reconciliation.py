"""End-to-end reconciliation tests across guard, ranker, audit vault, and edition diff."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cosmetic_inci_query.alias_equiv_solver import CanonicalMapping
from cosmetic_inci_query.banlist_vocab_store import BanTier, BanlistVocabStoreService, IngredientRule, detect_rule_conflicts
from cosmetic_inci_query.canary_lexicon_ctrl import CanaryLexiconCtrlService, SwitchDecision
from cosmetic_inci_query.core import LexiconWALDatabase
from cosmetic_inci_query.formula_query_ranker import FormulaQueryRankerService
from cosmetic_inci_query.inci_audit_vault import InciAuditVaultService
from cosmetic_inci_query.inci_span_parser import InciSpanParserService
from cosmetic_inci_query.restricted_dose_guard import RestrictedDoseGuardService


def _snapshot(edition_id: str, rules: list[IngredientRule], digest: str, status: str = "ACTIVE"):
    by_inci: dict[str, tuple[IngredientRule, ...]] = {}
    by_cas: dict[str, tuple[IngredientRule, ...]] = {}
    for r in rules:
        by_inci[r.inci_name] = by_inci.get(r.inci_name, ()) + (r,)
        if r.cas:
            by_cas[r.cas] = by_cas.get(r.cas, ()) + (r,)
    conflicts = detect_rule_conflicts(rules)
    from cosmetic_inci_query.banlist_vocab_store.contracts import BanlistSnapshot
    from cosmetic_inci_query.banlist_vocab_store.rule_conflict import has_release_blocking_conflict

    return BanlistSnapshot(
        edition_id=edition_id,
        version=1,
        status=status,
        snapshot_digest=digest,
        rules=tuple(rules),
        by_inci=by_inci,
        by_cas=by_cas,
        conflicts=conflicts,
        has_blocking_conflict=has_release_blocking_conflict(conflicts),
    )


class TestGuardRankerReceiptReconciliation(unittest.TestCase):
    """Review, ranking, and receipt must reconcile against the same conflict set."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LexiconWALDatabase(Path(self.tmp.name) / "recon.db")
        self.guard = RestrictedDoseGuardService()
        self.ranker = FormulaQueryRankerService(db=self.db)
        self.vault = InciAuditVaultService(self.db)
        self.parser = InciSpanParserService()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_blocked_ingredient_never_enters_rewrite_pool_and_receipt_matches(self) -> None:
        """A ban lowered by a non-exempt restriction still blocks the rewrite candidate and receipt."""
        rules = [
            IngredientRule("BAN-ALL", "HYDROQUINONE", "123-31-9", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "ban"),
            IngredientRule(
                "REST-LEAVE", "HYDROQUINONE", "123-31-9", BanTier.RESTRICTED, "leave_on", 2.0, "", 20, "no exempt"
            ),
            IngredientRule(
                "NIA", "NIACINAMIDE", "98-92-0", BanTier.CONDITIONAL_ALLOWED, "ALL", 10.0, "", 80, "ok"
            ),
        ]
        snap = _snapshot("ed-block", rules, "dig-block")
        mappings = [
            CanonicalMapping("SP-01", "对苯二酚", "对苯二酚", "HYDROQUINONE", "123-31-9", "EXACT_UNION_FIND", 1.0, 1.0),
            CanonicalMapping("SP-02", "烟酰胺", "烟酰胺", "NIACINAMIDE", "98-92-0", "EXACT_UNION_FIND", 1.0, 5.0),
        ]
        ticket = self.guard.evaluate_mappings(mappings, snap, product_type="leave_on", ticket_id="TKT-1")

        # 1) review layer
        self.assertEqual(ticket.overall_verdict, "BLOCKED")
        self.assertEqual(ticket.blocked_ingredients, ("HYDROQUINONE",))
        self.assertEqual(ticket.conflict_level, "BLOCKER")
        self.assertTrue(ticket.release_blocked)

        # 2) ranking layer: prohibited node masked out of every path
        parsed = self.parser.parse_query("对苯二酚 1% + 烟酰胺 5% 精华", query_id="Q-1")
        graph = self.ranker.rank_rewrites(parsed, mappings, ticket)
        node_states = {n.label: n.node_state for n in graph.nodes}
        self.assertEqual(node_states["HYDROQUINONE"], "PROHIBITED_INCI")
        for path in graph.ranked_paths:
            self.assertNotIn("HYDROQUINONE", path.tokens)
        self.assertIn("NIACINAMIDE", graph.ranked_paths[0].tokens)

        # 3) receipt layer carries the identical graded conflict and release decision
        decision = SwitchDecision("f1", "default", 0, "ed-block", "ACTIVE", "dig-block", False, "ROUTE")
        receipt = self.vault.record_receipt("RCPT-1", parsed, mappings, decision, ticket, graph)
        payload = self.db.list_audit_receipts()[0]
        import json

        body = json.loads(payload["receipt_json"])
        self.assertEqual(body["verdict"], "BLOCKED")
        self.assertEqual(body["conflict_level"], "BLOCKER")
        self.assertTrue(body["release_blocked"])
        self.assertEqual(body["rule_conflicts"][0]["rule_ids"], ["BAN-ALL", "REST-LEAVE"])
        self.assertNotIn("HYDROQUINONE", body["top_rewrite_tokens"])
        # stored receipt still verifies cleanly under SHA-256 reconciliation
        summary = self.vault.reconcile_edition()
        self.assertTrue(summary.integrity_ok)
        self.assertEqual(receipt.blocked_ingredients, ("HYDROQUINONE",))

    def test_exemption_path_reconciles_without_conflict(self) -> None:
        """The legitimate exemption special case flows through all layers with no conflict flagged."""
        rules = [
            IngredientRule("BAN-ALL", "KOJIC ACID", "501-30-4", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "ban"),
            IngredientRule(
                "EX-RINSE",
                "KOJIC ACID",
                "501-30-4",
                BanTier.RESTRICTED,
                "rinse_off",
                1.0,
                "",
                15,
                "exempt",
                exemption_scope="rinse_off",
            ),
        ]
        snap = _snapshot("ed-exempt", rules, "dig-exempt")
        self.assertEqual(snap.conflicts, ())
        mappings = [
            CanonicalMapping("SP-01", "曲酸", "曲酸", "KOJIC ACID", "501-30-4", "EXACT_UNION_FIND", 1.0, 0.5),
        ]
        ticket = self.guard.evaluate_mappings(mappings, snap, product_type="rinse_off", ticket_id="TKT-2")
        self.assertNotEqual(ticket.overall_verdict, "BLOCKED")
        self.assertEqual(ticket.conflict_level, "")
        self.assertFalse(ticket.release_blocked)
        parsed = self.parser.parse_query("曲酸 0.5% 洁面", query_id="Q-2", product_type="rinse_off")
        graph = self.ranker.rank_rewrites(parsed, mappings, ticket)
        self.assertIn("KOJIC ACID", graph.ranked_paths[0].tokens)


class TestEditionDiffSeparatesGradeAndScope(unittest.TestCase):
    """Diff must distinguish ingredient tier grade changes from per-form quota changes."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LexiconWALDatabase(Path(self.tmp.name) / "diff.db")
        self.ctrl = CanaryLexiconCtrlService(self.db)
        self.store = BanlistVocabStoreService(self.db, canary_ctrl=self.ctrl)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_diff_reports_tier_grade_and_scope_limit_separately(self) -> None:
        base_rules = [
            {
                "rule_id": "R1",
                "inci_name": "NIACINAMIDE",
                "cas": "98-92-0",
                "tier": "CONDITIONAL_ALLOWED",
                "product_scope": "ALL",
                "max_percent": 10.0,
                "regulatory_priority": 80,
                "reason": "base",
            },
            {
                "rule_id": "R2",
                "inci_name": "RETINOL",
                "cas": "68-26-8",
                "tier": "RESTRICTED",
                "product_scope": "leave_on",
                "max_percent": 0.5,
                "regulatory_priority": 20,
                "reason": "base",
            },
        ]
        target_rules = [
            {
                "rule_id": "R1",
                "inci_name": "NIACINAMIDE",
                "cas": "98-92-0",
                "tier": "RESTRICTED",
                "product_scope": "leave_on",
                "max_percent": 5.0,
                "regulatory_priority": 25,
                "reason": "downgraded tier + tightened",
            },
            {
                "rule_id": "R2",
                "inci_name": "RETINOL",
                "cas": "68-26-8",
                "tier": "RESTRICTED",
                "product_scope": "leave_on",
                "max_percent": 0.3,
                "regulatory_priority": 15,
                "reason": "tightened only",
            },
        ]
        self.ctrl.publish_edition("ed-base", base_rules, status="ACTIVE")
        self.ctrl.publish_edition("ed-target", target_rules, status="DRAFT")
        diff = self.store.compare_editions("ed-base", "ed-target")

        # Ingredient-level grade movement (R1 CONDITIONAL_ALLOWED -> RESTRICTED = stricter).
        grade = {c.rule_id: c for c in diff.tier_grade_changes}
        self.assertEqual(grade["R1"].direction, "UPGRADED")
        self.assertEqual((grade["R1"].base_tier, grade["R1"].target_tier),
                         ("CONDITIONAL_ALLOWED", "RESTRICTED"))
        self.assertNotIn("R2", grade)

        # Dosage-form-level quota movements kept distinct by rule and scope.
        scope = {(c.rule_id, c.product_scope): c for c in diff.scope_limit_changes}
        self.assertEqual(scope[("R1", "leave_on")].direction, "TIGHTENED")
        self.assertEqual(scope[("R2", "leave_on")].direction, "TIGHTENED")
        self.assertEqual(scope[("R2", "leave_on")].target_max_percent, 0.3)


if __name__ == "__main__":
    unittest.main()
