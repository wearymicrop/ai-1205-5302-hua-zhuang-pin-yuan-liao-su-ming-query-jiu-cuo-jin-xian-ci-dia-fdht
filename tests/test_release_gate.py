"""Tests for the release gate that blocks cutover of contradictory rule editions."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cosmetic_inci_query.canary_lexicon_ctrl import CanaryLexiconCtrlService, ReleaseGateError, StaleEditionError
from cosmetic_inci_query.core import LexiconWALDatabase


def _conflicted_rules() -> list[dict[str, object]]:
    return [
        {
            "rule_id": "BAN-ALL",
            "inci_name": "HYDROQUINONE",
            "cas": "123-31-9",
            "tier": "PROHIBITED",
            "product_scope": "ALL",
            "max_percent": 0.0,
            "synergy_group": "",
            "regulatory_priority": 10,
            "reason": "global ban",
            "exemption_scope": "",
        },
        {
            "rule_id": "REST-LEAVE",
            "inci_name": "HYDROQUINONE",
            "cas": "123-31-9",
            "tier": "RESTRICTED",
            "product_scope": "leave_on",
            "max_percent": 2.0,
            "synergy_group": "",
            "regulatory_priority": 20,
            "reason": "dosage form rule without exemption",
            "exemption_scope": "",
        },
    ]


def _clean_rules() -> list[dict[str, object]]:
    return [
        {
            "rule_id": "R1",
            "inci_name": "RETINOL",
            "cas": "68-26-8",
            "tier": "RESTRICTED",
            "product_scope": "leave_on",
            "max_percent": 0.3,
            "synergy_group": "",
            "regulatory_priority": 20,
            "reason": "clean limit",
            "exemption_scope": "",
        }
    ]


class TestReleaseGate(unittest.TestCase):
    """Contradictory editions must never be cut over wholesale."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LexiconWALDatabase(Path(self.tmp.name) / "gate.db")
        self.ctrl = CanaryLexiconCtrlService(self.db)
        self.ctrl.publish_edition("ed-clean", _clean_rules(), status="DRAFT", canary_bps=0)
        self.ctrl.publish_edition("ed-conflict", _conflicted_rules(), status="DRAFT", canary_bps=0)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_evaluate_release_gate_reports_blocker(self) -> None:
        """The gate grades the contradiction and surfaces a BLOCKER with both rule ids."""
        conflicts = self.ctrl.inspect_rule_conflicts("ed-conflict")
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].conflict_level, "BLOCKER")
        self.assertEqual(conflicts[0].rule_ids, ("BAN-ALL", "REST-LEAVE"))
        self.assertTrue(conflicts[0].blocks_release)
        # The enforcing gate raises on the same graded set.
        with self.assertRaises(ReleaseGateError):
            self.ctrl.evaluate_release_gate("ed-conflict")

    def test_activate_canary_blocked_without_state_mutation(self) -> None:
        """Activation raises ReleaseGateError and leaves the edition in DRAFT (no partial cutover)."""
        before = self.db.get_edition("ed-conflict")
        with self.assertRaises(ReleaseGateError) as ctx:
            self.ctrl.activate_canary("ed-conflict", expected_version=1, canary_bps=3000)
        self.assertEqual(ctx.exception.code, "RULE_CONFLICT_RELEASE_BLOCKED")
        after = self.db.get_edition("ed-conflict")
        self.assertEqual(after["status"], "DRAFT")
        self.assertEqual(after["version"], before["version"])

    def test_promote_to_active_blocked_and_keeps_current_active(self) -> None:
        """Promotion is refused and the previously ACTIVE edition stays ACTIVE."""
        stable = self.ctrl.publish_edition(
            "ed-stable", _clean_rules(), status="DRAFT", canary_bps=0, expected_version=None
        )
        self.ctrl.promote_to_active("ed-stable", expected_version=stable.version)
        with self.assertRaises(ReleaseGateError):
            self.ctrl.promote_to_active("ed-conflict", expected_version=1)
        editions = {e.edition_id: e for e in self.ctrl.list_editions()}
        self.assertEqual(editions["ed-stable"].status, "ACTIVE")
        self.assertEqual(editions["ed-conflict"].status, "DRAFT")

    def test_clean_edition_passes_gate_and_promotes(self) -> None:
        """An edition without blocking contradictions promotes normally."""
        self.ctrl.publish_edition("ed-clean-2", _clean_rules(), status="DRAFT", canary_bps=0)
        promoted = self.ctrl.promote_to_active("ed-clean-2", expected_version=1)
        self.assertEqual(promoted.status, "ACTIVE")

    def test_gate_can_be_explicitly_bypassed_for_emergency_rollback(self) -> None:
        """Operators retain an explicit escape hatch; default behavior stays safe."""
        activated = self.ctrl.activate_canary(
            "ed-conflict", expected_version=1, canary_bps=100, enforce_release_gate=False
        )
        self.assertEqual(activated.status, "CANARY")

    def test_stale_version_still_rejected_before_gate_logic(self) -> None:
        """Optimistic locking remains effective independently of the conflict gate."""
        with self.assertRaises(StaleEditionError):
            self.ctrl.activate_canary("ed-clean", expected_version=999)


if __name__ == "__main__":
    unittest.main()
