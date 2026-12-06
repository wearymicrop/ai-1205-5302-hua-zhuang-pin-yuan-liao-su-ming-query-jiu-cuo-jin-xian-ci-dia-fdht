"""Unit tests for inci_audit_vault subpackage."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from cosmetic_inci_query.alias_equiv_solver import CanonicalMapping
from cosmetic_inci_query.canary_lexicon_ctrl import SwitchDecision
from cosmetic_inci_query.core import CosmeticDomainError, LexiconWALDatabase
from cosmetic_inci_query.formula_query_ranker import RankedRewriteGraph, RewritePath
from cosmetic_inci_query.inci_audit_vault import InciAuditVaultService
from cosmetic_inci_query.inci_span_parser import InciSpanParserService
from cosmetic_inci_query.restricted_dose_guard import BlockTicket, GuardVerdict


class TestInciAuditVault(unittest.TestCase):
    """Tests for persistent audit receipts, digest alignment checks, and atomic export."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LexiconWALDatabase(Path(self.tmp.name) / "audit.db")
        self.vault = InciAuditVaultService(self.db)
        self.parser = InciSpanParserService()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _build_aligned_inputs(self, edition_id: str = "ed-1", digest: str = "dig-1", verdict: str = "PASS"):
        parsed = self.parser.parse_query("烟酰胺 5% 精华", query_id="Q-AUD")
        mappings = [CanonicalMapping("SP-01", "烟酰胺", "烟酰胺", "NIACINAMIDE", "98-92-0", "EXACT_UNION_FIND", 1.0, 5.0)]
        decision = SwitchDecision("f1", "default", 100, edition_id, "ACTIVE", digest, False, "STABLE_ACTIVE_ROUTE")
        ticket = BlockTicket(
            "TKT-1",
            edition_id,
            digest,
            "leave_on",
            verdict,
            ("HYDROQUINONE",) if verdict == "BLOCKED" else (),
            (),
            (),
            (GuardVerdict("SP-01", "NIACINAMIDE", "98-92-0", 5.0, verdict, "R1", "COMPLIANT_DOSAGE", 10.0),),
            ("COMPLIANT_DOSAGE",),
        )
        graph = RankedRewriteGraph(
            query_id="Q-AUD",
            edition_id=edition_id,
            edition_digest=digest,
            policy_hash="pol-1",
            cache_key="ck-1",
            cache_hit=False,
            nodes=(),
            ranked_paths=(RewritePath("RW-01", ("NIACINAMIDE",), ("START", "ALLOWED_INCI", "END"), 2.5, 2.5, 1.0, True),),
        )
        return parsed, mappings, decision, ticket, graph

    def test_record_and_reconcile_aligned_receipt(self) -> None:
        """Recording an aligned receipt passes SHA-256 reconciliation."""
        parsed, mappings, decision, ticket, graph = self._build_aligned_inputs()
        rcpt = self.vault.record_receipt("RCPT-1", parsed, mappings, decision, ticket, graph)
        self.assertTrue(rcpt.propagation.digests_aligned)
        summary = self.vault.reconcile_edition()
        self.assertTrue(summary.integrity_ok)
        self.assertEqual(summary.total_receipts, 1)
        self.assertEqual(summary.passed_count, 1)

    def test_reject_mismatched_cross_module_edition_digest(self) -> None:
        """Mismatched edition digest between router and ranker raises EDITION_DIGEST_DRIFT."""
        parsed, mappings, decision, ticket, graph = self._build_aligned_inputs()
        bad_graph = RankedRewriteGraph(
            query_id=graph.query_id,
            edition_id=graph.edition_id,
            edition_digest="stale-digest",
            policy_hash=graph.policy_hash,
            cache_key=graph.cache_key,
            cache_hit=False,
            nodes=(),
            ranked_paths=graph.ranked_paths,
        )
        with self.assertRaises(CosmeticDomainError) as ctx:
            self.vault.record_receipt("RCPT-BAD", parsed, mappings, decision, ticket, bad_graph)
        self.assertEqual(ctx.exception.code, "EDITION_DIGEST_DRIFT")

    def test_reconcile_detects_tampered_stored_receipt_json(self) -> None:
        """Tampering with stored receipt_json triggers digest_mismatch_count > 0."""
        parsed, mappings, decision, ticket, graph = self._build_aligned_inputs()
        self.vault.record_receipt("RCPT-TAMPER", parsed, mappings, decision, ticket, graph)
        with self.db.connection() as conn:
            conn.execute("UPDATE audit_receipts SET payload_sha256 = 'badsha' WHERE receipt_id = 'RCPT-TAMPER';")
        summary = self.vault.reconcile_edition()
        self.assertFalse(summary.integrity_ok)
        self.assertEqual(summary.digest_mismatch_count, 1)

    def test_reconcile_filters_by_edition_id(self) -> None:
        """Reconcile edition filter isolates receipts belonging to a single lexicon edition."""
        p1, m1, d1, t1, g1 = self._build_aligned_inputs("ed-1", "dig-1", "PASS")
        p2, m2, d2, t2, g2 = self._build_aligned_inputs("ed-2", "dig-2", "BLOCKED")
        self.vault.record_receipt("R1", p1, m1, d1, t1, g1)
        self.vault.record_receipt("R2", p2, m2, d2, t2, g2)
        s2 = self.vault.reconcile_edition("ed-2")
        self.assertEqual(s2.total_receipts, 1)
        self.assertEqual(s2.blocked_count, 1)

    def test_export_receipts_json_writes_atomic_bundle(self) -> None:
        """Atomic JSON export writes valid summary and receipts bundle inside temp dir."""
        parsed, mappings, decision, ticket, graph = self._build_aligned_inputs()
        self.vault.record_receipt("RCPT-EXP", parsed, mappings, decision, ticket, graph)
        out = Path(self.tmp.name) / "exports" / "receipts.json"
        written = self.vault.export_receipts_json(out)
        self.assertTrue(written.is_file())
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(data["summary"]["total_receipts"], 1)
        self.assertEqual(data["receipts"][0]["receipt_id"], "RCPT-EXP")

    def test_empty_vault_reconciles_cleanly(self) -> None:
        """Empty audit vault returns zero totals with integrity_ok=True."""
        summary = self.vault.reconcile_edition()
        self.assertEqual(summary.total_receipts, 0)
        self.assertTrue(summary.integrity_ok)


if __name__ == "__main__":
    unittest.main()
