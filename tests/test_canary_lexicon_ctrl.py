"""Unit tests for canary_lexicon_ctrl subpackage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cosmetic_inci_query.canary_lexicon_ctrl import CanaryLexiconCtrlService, StaleEditionError
from cosmetic_inci_query.core import LexiconWALDatabase


def _sample_rules(max_retinol: float) -> list[dict[str, object]]:
    return [
        {
            "rule_id": "R-RET",
            "inci_name": "RETINOL",
            "cas": "68-26-8",
            "tier": "RESTRICTED",
            "product_scope": "leave_on",
            "max_percent": max_retinol,
            "synergy_group": "",
            "regulatory_priority": 20,
            "reason": "Retinol limit",
        }
    ]


class TestCanaryLexiconCtrl(unittest.TestCase):
    """Tests for WAL persistence, optimistic locking, and deterministic canary routing."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "lexicon.db"
        self.db = LexiconWALDatabase(self.db_path)
        self.ctrl = CanaryLexiconCtrlService(self.db)
        self.ctrl.publish_edition("ed-stable", _sample_rules(0.5), status="ACTIVE", canary_bps=0)
        self.ctrl.publish_edition("ed-canary", _sample_rules(0.3), status="DRAFT", canary_bps=0)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wal_mode_enabled(self) -> None:
        """SQLite database operates in WAL journal mode."""
        self.assertEqual(self.db.journal_mode(), "wal")

    def test_optimistic_lock_rejects_stale_version(self) -> None:
        """Stale expected_version fails with StaleEditionError without mutating state."""
        ed = self.ctrl.activate_canary("ed-canary", expected_version=1, canary_bps=3000)
        self.assertEqual(ed.version, 2)
        self.assertEqual(ed.status, "CANARY")
        with self.assertRaises(StaleEditionError) as ctx:
            self.ctrl.promote_to_active("ed-canary", expected_version=1)
        self.assertEqual(ctx.exception.code, "STALE_EDITION_CONFLICT")
        self.assertEqual(ctx.exception.actual_version, 2)

    def test_promote_to_active_retires_previous_active(self) -> None:
        """Promoting canary edition atomically demotes previous ACTIVE edition to RETIRED."""
        self.ctrl.activate_canary("ed-canary", expected_version=1, canary_bps=5000)
        promoted = self.ctrl.promote_to_active("ed-canary", expected_version=2)
        self.assertEqual(promoted.status, "ACTIVE")
        editions = {e.edition_id: e for e in self.ctrl.list_editions()}
        self.assertEqual(editions["ed-stable"].status, "RETIRED")
        self.assertEqual(editions["ed-canary"].status, "ACTIVE")

    def test_deterministic_canary_routing_consistency(self) -> None:
        """Repeated routing calls for the same formulator_id select identical edition and bucket."""
        self.ctrl.activate_canary("ed-canary", expected_version=1, canary_bps=4000)
        d1 = self.ctrl.route_edition("formulator_101", channel="web")
        d2 = self.ctrl.route_edition("formulator_101", channel="web")
        self.assertEqual(d1, d2)

    def test_zero_and_full_canary_bps_boundaries(self) -> None:
        """0 bps routes all traffic to ACTIVE; 10000 bps routes all traffic to CANARY."""
        self.ctrl.activate_canary("ed-canary", expected_version=1, canary_bps=0)
        for i in range(10):
            self.assertFalse(self.ctrl.route_edition(f"user_{i}").is_canary)
        self.ctrl.activate_canary("ed-canary", expected_version=2, canary_bps=10000)
        for i in range(10):
            self.assertTrue(self.ctrl.route_edition(f"user_{i}").is_canary)

    def test_rollback_canary_restores_stable_routing(self) -> None:
        """Rolling back canary edition immediately restores 100% traffic to stable ACTIVE."""
        self.ctrl.activate_canary("ed-canary", expected_version=1, canary_bps=10000)
        rb = self.ctrl.rollback_canary("ed-canary", expected_version=2)
        self.assertEqual(rb.status, "ROLLED_BACK")
        decision = self.ctrl.route_edition("user_any")
        self.assertEqual(decision.selected_edition_id, "ed-stable")
        self.assertFalse(decision.is_canary)


if __name__ == "__main__":
    unittest.main()
