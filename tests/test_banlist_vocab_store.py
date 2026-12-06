"""Unit tests for banlist_vocab_store subpackage."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cosmetic_inci_query.banlist_vocab_store import BanTier, BanlistVocabStoreService
from cosmetic_inci_query.canary_lexicon_ctrl import CanaryLexiconCtrlService
from cosmetic_inci_query.core import CosmeticDomainError, LexiconWALDatabase


class TestBanlistVocabStore(unittest.TestCase):
    """Tests for versioned banlist snapshot loading, digest checks, and edition diffing."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LexiconWALDatabase(Path(self.tmp.name) / "vocab.db")
        self.ctrl = CanaryLexiconCtrlService(self.db)
        self.store = BanlistVocabStoreService(self.db, canary_ctrl=self.ctrl)
        self.store.seed_editions_from_dicts(
            [
                {
                    "edition_id": "v1-stable",
                    "status": "ACTIVE",
                    "canary_bps": 0,
                    "rules": [
                        {
                            "rule_id": "R1",
                            "inci_name": "HYDROQUINONE",
                            "cas": "123-31-9",
                            "tier": "PROHIBITED",
                            "product_scope": "ALL",
                            "max_percent": 0.0,
                            "regulatory_priority": 10,
                            "reason": "Prohibited",
                        },
                        {
                            "rule_id": "R2",
                            "inci_name": "RETINOL",
                            "cas": "68-26-8",
                            "tier": "RESTRICTED",
                            "product_scope": "leave_on",
                            "max_percent": 0.5,
                            "regulatory_priority": 20,
                            "reason": "Max 0.5%",
                        },
                    ],
                },
                {
                    "edition_id": "v2-canary",
                    "status": "CANARY",
                    "canary_bps": 10000,
                    "rules": [
                        {
                            "rule_id": "R1",
                            "inci_name": "HYDROQUINONE",
                            "cas": "123-31-9",
                            "tier": "PROHIBITED",
                            "product_scope": "ALL",
                            "max_percent": 0.0,
                            "regulatory_priority": 10,
                            "reason": "Prohibited",
                        },
                        {
                            "rule_id": "R2",
                            "inci_name": "RETINOL",
                            "cas": "68-26-8",
                            "tier": "RESTRICTED",
                            "product_scope": "leave_on",
                            "max_percent": 0.3,
                            "regulatory_priority": 15,
                            "reason": "Tightened to 0.3%",
                        },
                        {
                            "rule_id": "R3",
                            "inci_name": "SALICYLIC ACID",
                            "cas": "69-72-7",
                            "tier": "RESTRICTED",
                            "product_scope": "leave_on",
                            "max_percent": 2.0,
                            "regulatory_priority": 20,
                            "reason": "Max 2.0%",
                        },
                    ],
                },
            ]
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_load_snapshot_and_index_by_inci_and_cas(self) -> None:
        """Snapshot indexes rules cleanly by both INCI name and CAS number."""
        snap = self.store.load_snapshot("v1-stable")
        self.assertEqual(snap.edition_id, "v1-stable")
        self.assertEqual(len(snap.rules), 2)
        rules_by_cas = self.store.lookup_rules(snap, "UNKNOWN_NAME", cas="123-31-9")
        self.assertEqual(len(rules_by_cas), 1)
        self.assertEqual(rules_by_cas[0].tier, BanTier.PROHIBITED)

    def test_lookup_deduplicates_inci_and_cas_hits(self) -> None:
        """Looking up both matching INCI and CAS returns each rule once."""
        snap = self.store.load_snapshot("v1-stable")
        hits = self.store.lookup_rules(snap, "RETINOL", cas="68-26-8")
        self.assertEqual([h.rule_id for h in hits], ["R2"])

    def test_load_routed_snapshot_follows_canary_ctrl(self) -> None:
        """Routed snapshot tracks canary_ctrl routing decision automatically."""
        routed = self.store.load_routed_snapshot("formulator_1")
        self.assertEqual(routed.edition_id, "v2-canary")
        self.ctrl.rollback_canary("v2-canary", expected_version=1)
        routed_after = self.store.load_routed_snapshot("formulator_1")
        self.assertEqual(routed_after.edition_id, "v1-stable")

    def test_tampered_snapshot_digest_raises_mismatch(self) -> None:
        """Corrupted stored snapshot_digest is rejected during snapshot verification."""
        with self.db.connection() as conn:
            conn.execute("UPDATE lexicon_editions SET snapshot_digest = 'tampered' WHERE edition_id = 'v1-stable';")
        with self.assertRaises(CosmeticDomainError) as ctx:
            self.store.load_snapshot("v1-stable", verify_digest=True)
        self.assertEqual(ctx.exception.code, "SNAPSHOT_DIGEST_MISMATCH")

    def test_compare_editions_detects_added_and_tightened_rules(self) -> None:
        """Edition diff captures newly added rules and per-dosage-form tightened thresholds."""
        diff = self.store.compare_editions("v1-stable", "v2-canary")
        self.assertEqual(diff.added_rules, ("R3",))
        self.assertEqual(diff.removed_rules, ())
        # Legacy label now carries the dosage-form scope so ingredient and form stay distinct.
        self.assertIn("RETINOL[leave_on]:0.5->0.3", diff.tightened_limits)
        # Structured per-scope limit change keeps ingredient and dosage form separated.
        retinol_change = next(c for c in diff.scope_limit_changes if c.rule_id == "R2")
        self.assertEqual(retinol_change.inci_name, "RETINOL")
        self.assertEqual(retinol_change.product_scope, "leave_on")
        self.assertEqual((retinol_change.base_max_percent, retinol_change.target_max_percent), (0.5, 0.3))
        self.assertEqual(retinol_change.direction, "TIGHTENED")
        # Same rule_id with unchanged tier must not be reported as a grade change.
        self.assertEqual(diff.tier_grade_changes, ())

    def test_missing_edition_raises_edition_not_found(self) -> None:
        """Loading a non-existent edition raises EDITION_NOT_FOUND."""
        with self.assertRaises(CosmeticDomainError) as ctx:
            self.store.load_snapshot("non-existent")
        self.assertEqual(ctx.exception.code, "EDITION_NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
