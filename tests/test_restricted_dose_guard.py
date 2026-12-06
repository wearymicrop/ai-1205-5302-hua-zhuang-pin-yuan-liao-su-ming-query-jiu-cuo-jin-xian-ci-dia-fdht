"""Unit tests for restricted_dose_guard subpackage."""

from __future__ import annotations

import random
import unittest

from cosmetic_inci_query.banlist_vocab_store import BanTier, BanlistSnapshot, IngredientRule
from cosmetic_inci_query.restricted_dose_guard import DoseCheckItem, RestrictedDoseGuardService


def _make_snapshot(rules: list[IngredientRule]) -> BanlistSnapshot:
    by_inci: dict[str, tuple[IngredientRule, ...]] = {}
    by_cas: dict[str, tuple[IngredientRule, ...]] = {}
    for r in rules:
        by_inci[r.inci_name] = by_inci.get(r.inci_name, ()) + (r,)
        if r.cas:
            by_cas[r.cas] = by_cas.get(r.cas, ()) + (r,)
    return BanlistSnapshot(
        edition_id="test-ed",
        version=1,
        status="ACTIVE",
        snapshot_digest="digest-1",
        rules=tuple(rules),
        by_inci=by_inci,
        by_cas=by_cas,
    )


class TestRestrictedDoseGuard(unittest.TestCase):
    """Tests for priority-ordered rule conflict resolution and synergy cap guarding."""

    def setUp(self) -> None:
        self.guard = RestrictedDoseGuardService()
        self.rules = [
            IngredientRule("R-SAL-ALL", "SALICYLIC ACID", "69-72-7", BanTier.RESTRICTED, "ALL", 3.0, "SALICYLATES", 50, "General"),
            IngredientRule("R-SAL-LEAVE", "SALICYLIC ACID", "69-72-7", BanTier.RESTRICTED, "leave_on", 2.0, "SALICYLATES", 20, "Leave-on"),
            IngredientRule("R-PROH-HQ", "HYDROQUINONE", "123-31-9", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "Banned"),
            IngredientRule("R-ALLOW-HQ-OLD", "HYDROQUINONE", "123-31-9", BanTier.CONDITIONAL_ALLOWED, "leave_on", 2.0, "", 80, "Legacy"),
            IngredientRule("R-NIA", "NIACINAMIDE", "98-92-0", BanTier.CONDITIONAL_ALLOWED, "ALL", 10.0, "", 60, "Allowed"),
        ]

    def test_rule_order_permutation_invariance(self) -> None:
        """Shuffling rule order never alters winning rule, verdict, or conflict list."""
        items = [
            DoseCheckItem("SP-1", "SALICYLIC ACID", "69-72-7", 2.5),
            DoseCheckItem("SP-2", "NIACINAMIDE", "98-92-0", 5.0),
        ]
        snap_base = _make_snapshot(self.rules)
        t_base = self.guard.evaluate_items(items, snap_base, product_type="leave_on")

        rng = random.Random(5302)
        for _ in range(5):
            shuffled = list(self.rules)
            rng.shuffle(shuffled)
            snap_shuf = _make_snapshot(shuffled)
            t_shuf = self.guard.evaluate_items(items, snap_shuf, product_type="leave_on")
            self.assertEqual(t_base.overall_verdict, t_shuf.overall_verdict)
            self.assertEqual(t_base.item_verdicts[0].winning_rule_id, "R-SAL-LEAVE")
            self.assertEqual(t_base.item_verdicts, t_shuf.item_verdicts)

    def test_prohibited_overrides_conditional_allowed_in_conflict(self) -> None:
        """PROHIBITED rule beats legacy CONDITIONAL_ALLOWED and records conflict."""
        rules = [
            IngredientRule("R-ALLOW-HQ-ALL", "HYDROQUINONE", "123-31-9", BanTier.CONDITIONAL_ALLOWED, "ALL", 2.0, "", 80, "Legacy"),
            IngredientRule("R-PROH-HQ", "HYDROQUINONE", "123-31-9", BanTier.PROHIBITED, "ALL", 0.0, "", 10, "Banned"),
        ]
        snap = _make_snapshot(rules)
        ticket = self.guard.evaluate_items([DoseCheckItem("SP-1", "HYDROQUINONE", "123-31-9", 1.0)], snap, "leave_on")
        self.assertEqual(ticket.overall_verdict, "BLOCKED")
        self.assertEqual(ticket.blocked_ingredients, ("HYDROQUINONE",))
        self.assertTrue(ticket.item_verdicts[0].has_rule_conflict)
        self.assertEqual(ticket.item_verdicts[0].winning_rule_id, "R-PROH-HQ")

    def test_rinse_off_vs_leave_on_specificity(self) -> None:
        """Retinol at 0.45% fails stricter leave_on (0.3%) but warns near limit on rinse_off (0.5% ALL)."""
        rules = [
            IngredientRule("R-RET-ALL", "RETINOL", "68-26-8", BanTier.RESTRICTED, "ALL", 0.5, "", 50, "General"),
            IngredientRule("R-RET-LEAVE", "RETINOL", "68-26-8", BanTier.RESTRICTED, "leave_on", 0.3, "", 20, "Leave-on"),
        ]
        snap = _make_snapshot(rules)
        item = [DoseCheckItem("SP-1", "RETINOL", "68-26-8", 0.45)]
        leave_t = self.guard.evaluate_items(item, snap, product_type="leave_on")
        rinse_t = self.guard.evaluate_items(item, snap, product_type="rinse_off")
        self.assertEqual(leave_t.overall_verdict, "DOSAGE_EXCEEDED")
        self.assertEqual(rinse_t.overall_verdict, "WARN_NEAR_LIMIT")

    def test_near_limit_warning_threshold(self) -> None:
        """Dosage >= 85% of cap triggers WARN_NEAR_LIMIT without blocking."""
        snap = _make_snapshot(self.rules)
        ticket = self.guard.evaluate_items([DoseCheckItem("SP-1", "NIACINAMIDE", "98-92-0", 9.0)], snap, "leave_on")
        self.assertEqual(ticket.overall_verdict, "WARN_NEAR_LIMIT")
        self.assertIn("NEAR_DOSAGE_LIMIT", ticket.reason_codes)

    def test_synergy_group_total_cap_enforcement(self) -> None:
        """Combined salicylate ingredients exceeding synergy cap trigger SYNERGY_CAP_EXCEEDED."""
        rules = self.rules + [
            IngredientRule("R-BETAINE-SAL", "BETAINE SALICYLATE", "17671-53-3", BanTier.RESTRICTED, "leave_on", 1.5, "SALICYLATES", 25, "Limit 1.5%"),
        ]
        snap = _make_snapshot(rules)
        items = [
            DoseCheckItem("SP-1", "SALICYLIC ACID", "69-72-7", 1.4),
            DoseCheckItem("SP-2", "BETAINE SALICYLATE", "17671-53-3", 1.2),
        ]
        ticket = self.guard.evaluate_items(items, snap, product_type="leave_on")
        self.assertEqual(ticket.overall_verdict, "DOSAGE_EXCEEDED")
        self.assertTrue(any("SALICYLATES" in v for v in ticket.synergy_violations))

    def test_unrestricted_ingredient_passes_cleanly(self) -> None:
        """Ingredient with no restricting rules returns PASS with NO_RESTRICTING_RULE."""
        snap = _make_snapshot(self.rules)
        ticket = self.guard.evaluate_items([DoseCheckItem("SP-1", "SODIUM HYALURONATE", "9067-32-7", 1.0)], snap)
        self.assertEqual(ticket.overall_verdict, "PASS")
        self.assertEqual(ticket.item_verdicts[0].reason_code, "NO_RESTRICTING_RULE")


if __name__ == "__main__":
    unittest.main()
