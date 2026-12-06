"""Tests for prohibition-vs-restriction precedence and explicit exemption handling."""

from __future__ import annotations

import random
import unittest

from cosmetic_inci_query.banlist_vocab_store import BanTier, BanlistSnapshot, IngredientRule, detect_rule_conflicts
from cosmetic_inci_query.restricted_dose_guard import DoseCheckItem, RestrictedDoseGuardService


def _make_snapshot(rules: list[IngredientRule]) -> BanlistSnapshot:
    by_inci: dict[str, tuple[IngredientRule, ...]] = {}
    by_cas: dict[str, tuple[IngredientRule, ...]] = {}
    for r in rules:
        by_inci[r.inci_name] = by_inci.get(r.inci_name, ()) + (r,)
        if r.cas:
            by_cas[r.cas] = by_cas.get(r.cas, ()) + (r,)
    conflicts = detect_rule_conflicts(rules)
    blocking = any(c.blocks_release for c in conflicts)
    return BanlistSnapshot(
        edition_id="test-ed",
        version=1,
        status="DRAFT",
        snapshot_digest="digest-1",
        rules=tuple(rules),
        by_inci=by_inci,
        by_cas=by_cas,
        conflicts=conflicts,
        has_blocking_conflict=blocking,
    )


class TestProhibitionExemptionPrecedence(unittest.TestCase):
    """The four regulatory invariants from the raw-material rewrite recall spec."""

    def setUp(self) -> None:
        self.guard = RestrictedDoseGuardService()

    def test_dosage_form_restriction_cannot_lower_global_prohibition(self) -> None:
        """A leave_on RESTRICTED rule must never push a globally banned ingredient into the pool."""
        rules = [
            IngredientRule("BAN-ALL", "HYDROQUINONE", "123-31-9", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "ban"),
            IngredientRule(
                "REST-LEAVE", "HYDROQUINONE", "123-31-9", BanTier.RESTRICTED, "leave_on", 2.0, "", 20, "no exemption"
            ),
        ]
        snap = _make_snapshot(rules)
        self.assertTrue(snap.has_blocking_conflict)
        self.assertEqual(snap.conflicts[0].conflict_level, "BLOCKER")

        ticket = self.guard.evaluate_items(
            [DoseCheckItem("SP-1", "HYDROQUINONE", "123-31-9", 1.0)], snap, product_type="leave_on"
        )
        verdict = ticket.item_verdicts[0]
        self.assertEqual(ticket.overall_verdict, "BLOCKED")
        self.assertEqual(verdict.winning_rule_id, "BAN-ALL")
        self.assertFalse(verdict.exemption_applied)
        self.assertEqual(verdict.conflict_level, "BLOCKER")
        self.assertTrue(ticket.release_blocked)

    def test_prohibition_holds_under_rule_permutation(self) -> None:
        """Severity-first ordering keeps the ban regardless of input rule order."""
        rules = [
            IngredientRule("BAN-ALL", "HYDROQUINONE", "123-31-9", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "ban"),
            IngredientRule(
                "REST-LEAVE", "HYDROQUINONE", "123-31-9", BanTier.RESTRICTED, "leave_on", 2.0, "", 20, "x"
            ),
        ]
        rng = random.Random(5302)
        for _ in range(6):
            shuffled = list(rules)
            rng.shuffle(shuffled)
            snap = _make_snapshot(shuffled)
            ticket = self.guard.evaluate_items(
                [DoseCheckItem("SP-1", "HYDROQUINONE", "123-31-9", 1.0)], snap, "leave_on"
            )
            self.assertEqual(ticket.item_verdicts[0].winning_rule_id, "BAN-ALL")
            self.assertEqual(ticket.overall_verdict, "BLOCKED")

    def test_explicit_exemption_allows_legitimate_special_case_only_in_scope(self) -> None:
        """An explicit rinse_off exemption relaxes the ban on rinse_off but not leave_on."""
        rules = [
            IngredientRule("BAN-ALL", "KOJIC ACID", "501-30-4", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "ban"),
            IngredientRule(
                "EXEMPT-RINSE",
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
        snap = _make_snapshot(rules)
        # Explicit, in-scope exemption is not a contradiction at all.
        self.assertEqual(snap.conflicts, ())
        self.assertFalse(snap.has_blocking_conflict)

        leave = self.guard.evaluate_items(
            [DoseCheckItem("SP-1", "KOJIC ACID", "501-30-4", 0.5)], snap, "leave_on"
        ).item_verdicts[0]
        rinse_ok = self.guard.evaluate_items(
            [DoseCheckItem("SP-1", "KOJIC ACID", "501-30-4", 0.5)], snap, "rinse_off"
        ).item_verdicts[0]
        rinse_over = self.guard.evaluate_items(
            [DoseCheckItem("SP-1", "KOJIC ACID", "501-30-4", 1.5)], snap, "rinse_off"
        ).item_verdicts[0]

        self.assertEqual(leave.verdict, "BLOCKED")
        self.assertFalse(leave.exemption_applied)
        self.assertEqual(rinse_ok.verdict, "PASS")
        self.assertTrue(rinse_ok.exemption_applied)
        self.assertEqual(rinse_ok.winning_rule_id, "EXEMPT-RINSE")
        self.assertEqual(rinse_over.verdict, "DOSAGE_EXCEEDED")
        self.assertTrue(rinse_over.exemption_applied)

    def test_exemption_for_different_scope_does_not_relieve_ban(self) -> None:
        """A rinse_off exemption never relaxes the prohibition for a leave_on product."""
        rules = [
            IngredientRule("BAN-ALL", "KOJIC ACID", "501-30-4", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "ban"),
            IngredientRule(
                "EXEMPT-RINSE",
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
        snap = _make_snapshot(rules)
        leave = self.guard.evaluate_items(
            [DoseCheckItem("SP-1", "KOJIC ACID", "501-30-4", 0.1)], snap, "leave_on"
        ).item_verdicts[0]
        self.assertEqual(leave.verdict, "BLOCKED")
        self.assertEqual(leave.winning_rule_id, "BAN-ALL")

    def test_tier_conflict_without_exemption_is_major_and_blocks(self) -> None:
        """RESTRICTED vs CONDITIONAL_ALLOWED on the same form, no exemption -> MAJOR, strict wins."""
        rules = [
            IngredientRule("REST", "X ACID", "1-1-1", BanTier.RESTRICTED, "leave_on", 2.0, "", 20, "r"),
            IngredientRule("ALLOW", "X ACID", "1-1-1", BanTier.CONDITIONAL_ALLOWED, "leave_on", 8.0, "", 80, "a"),
        ]
        snap = _make_snapshot(rules)
        self.assertEqual(snap.conflicts[0].conflict_level, "MAJOR")
        self.assertTrue(snap.has_blocking_conflict)
        ticket = self.guard.evaluate_items([DoseCheckItem("SP-1", "X ACID", "1-1-1", 5.0)], snap, "leave_on")
        self.assertEqual(ticket.item_verdicts[0].winning_rule_id, "REST")
        self.assertEqual(ticket.item_verdicts[0].verdict, "DOSAGE_EXCEEDED")
        self.assertTrue(ticket.release_blocked)

    def test_same_form_divergent_same_tier_limits_are_minor_non_blocking(self) -> None:
        """Two same-tier rules on the identical form with different caps -> MINOR, tighter wins."""
        rules = [
            IngredientRule("L1", "Y ACID", "2-2-2", BanTier.RESTRICTED, "leave_on", 2.0, "", 20, "a"),
            IngredientRule("L2", "Y ACID", "2-2-2", BanTier.RESTRICTED, "leave_on", 3.0, "", 30, "b"),
        ]
        snap = _make_snapshot(rules)
        self.assertEqual(snap.conflicts[0].conflict_level, "MINOR")
        self.assertFalse(snap.has_blocking_conflict)
        ticket = self.guard.evaluate_items([DoseCheckItem("SP-1", "Y ACID", "2-2-2", 2.5)], snap, "leave_on")
        self.assertEqual(ticket.item_verdicts[0].winning_rule_id, "L1")
        self.assertEqual(ticket.item_verdicts[0].verdict, "DOSAGE_EXCEEDED")
        self.assertFalse(ticket.release_blocked)

    def test_generic_vs_form_same_tier_layering_is_not_a_conflict(self) -> None:
        """ALL 3% vs leave_on 2% are layered dosage-form caps, not a contradiction."""
        rules = [
            IngredientRule("ALL", "SALICYLIC ACID", "69-72-7", BanTier.RESTRICTED, "ALL", 3.0, "S", 50, "g"),
            IngredientRule("LEAVE", "SALICYLIC ACID", "69-72-7", BanTier.RESTRICTED, "leave_on", 2.0, "S", 20, "l"),
        ]
        snap = _make_snapshot(rules)
        self.assertEqual(snap.conflicts, ())
        ticket = self.guard.evaluate_items(
            [DoseCheckItem("SP-1", "SALICYLIC ACID", "69-72-7", 2.5)], snap, "leave_on"
        )
        self.assertEqual(ticket.item_verdicts[0].winning_rule_id, "LEAVE")


if __name__ == "__main__":
    unittest.main()
