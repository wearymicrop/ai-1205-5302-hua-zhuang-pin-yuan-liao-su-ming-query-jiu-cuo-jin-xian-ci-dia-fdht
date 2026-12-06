"""Unit tests for formula_query_ranker subpackage."""

from __future__ import annotations

import decimal
import math
import tempfile
import unittest
from pathlib import Path

from cosmetic_inci_query.alias_equiv_solver import CanonicalMapping
from cosmetic_inci_query.core import LexiconWALDatabase
from cosmetic_inci_query.formula_query_ranker import FormulaQueryRankerService, QueryEvalCase
from cosmetic_inci_query.formula_query_ranker.beam_rewriter import verify_pipeline_dag
from cosmetic_inci_query.inci_span_parser import InciSpanParserService
from cosmetic_inci_query.restricted_dose_guard import BlockTicket, GuardVerdict


class TestFormulaQueryRanker(unittest.TestCase):
    """Tests for LogSumExp stability, beam constraints, cache invalidation, and IR metrics."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LexiconWALDatabase(Path(self.tmp.name) / "ranker.db")
        self.ranker = FormulaQueryRankerService(db=self.db)
        self.parser = InciSpanParserService()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_extreme_logits_logsumexp_and_decimal_parity(self) -> None:
        """LogSumExp and Softmax under +/-500 logits match high-precision Decimal without NaN/Inf."""
        logits = [500.0, 498.5, -500.0, 12.0]
        res = self.ranker.normalize_logits(logits)
        lse = res["logsumexp"]
        probs = res["probabilities"]
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)
        for p in probs:
            self.assertTrue(math.isfinite(p) and p >= 0.0)

        with decimal.localcontext() as ctx:
            ctx.prec = 80
            d_logits = [decimal.Decimal(str(x)) for x in logits]
            m = max(d_logits)
            d_lse = float(m + sum((x - m).exp() for x in d_logits).ln())
        self.assertLess(abs(lse - d_lse), 1e-6)

    def test_beam_search_masks_prohibited_nodes_and_avoids_empty_or_repeats(self) -> None:
        """Prohibited nodes are masked from rewrite paths and paths terminate validly without loops."""
        parsed = self.parser.parse_query("对苯二酚 2% + 烟酰胺 5% + 玻尿酸钠 1% 精华", query_id="Q-BEAM")
        mappings = [
            CanonicalMapping("SP-01", "对苯二酚", "对苯二酚", "HYDROQUINONE", "123-31-9", "EXACT_UNION_FIND", 1.0, 2.0),
            CanonicalMapping("SP-02", "烟酰胺", "烟酰胺", "NIACINAMIDE", "98-92-0", "EXACT_UNION_FIND", 1.0, 5.0),
            CanonicalMapping("SP-03", "玻尿酸钠", "玻尿酸钠", "SODIUM HYALURONATE", "9067-32-7", "EXACT_UNION_FIND", 1.0, 1.0),
        ]
        ticket = BlockTicket(
            ticket_id="TKT-1",
            edition_id="ed-1",
            edition_digest="dig-1",
            product_type="leave_on",
            overall_verdict="BLOCKED",
            blocked_ingredients=("HYDROQUINONE",),
            exceeded_ingredients=(),
            synergy_violations=(),
            item_verdicts=(
                GuardVerdict("SP-01", "HYDROQUINONE", "123-31-9", 2.0, "BLOCKED", "R-HQ", "PROHIBITED_INGREDIENT", 0.0),
                GuardVerdict("SP-02", "NIACINAMIDE", "98-92-0", 5.0, "PASS", "R-NIA", "COMPLIANT_DOSAGE", 10.0),
                GuardVerdict("SP-03", "SODIUM HYALURONATE", "9067-32-7", 1.0, "PASS", "DEFAULT", "NO_RESTRICTING_RULE", None),
            ),
            reason_codes=("PROHIBITED_INGREDIENT",),
        )
        graph = self.ranker.rank_rewrites(parsed, mappings, ticket)
        self.assertTrue(graph.ranked_paths)
        for path in graph.ranked_paths:
            self.assertTrue(path.terminated_validly)
            self.assertNotIn("HYDROQUINONE", path.tokens)
            self.assertEqual(len(path.tokens), len(set(path.tokens)))

    def test_cache_invalidates_when_edition_digest_or_policy_changes(self) -> None:
        """Changing edition_digest or ranker hyperparams invalidates cached rewrite paths."""
        parsed = self.parser.parse_query("烟酰胺 5% 精华", query_id="Q-CACHE")
        mappings = [
            CanonicalMapping("SP-01", "烟酰胺", "烟酰胺", "NIACINAMIDE", "98-92-0", "EXACT_UNION_FIND", 1.0, 5.0),
        ]
        verdicts = (GuardVerdict("SP-01", "NIACINAMIDE", "98-92-0", 5.0, "PASS", "R-NIA", "COMPLIANT_DOSAGE", 10.0),)
        t1 = BlockTicket("T1", "ed-1", "digest-A", "leave_on", "PASS", (), (), (), verdicts, ("COMPLIANT_DOSAGE",))
        g1 = self.ranker.rank_rewrites(parsed, mappings, t1)
        self.assertFalse(g1.cache_hit)

        g1_repeat = self.ranker.rank_rewrites(parsed, mappings, t1)
        self.assertTrue(g1_repeat.cache_hit)

        t2 = BlockTicket("T2", "ed-2", "digest-B", "leave_on", "PASS", (), (), (), verdicts, ("COMPLIANT_DOSAGE",))
        g2 = self.ranker.rank_rewrites(parsed, mappings, t2)
        self.assertFalse(g2.cache_hit)
        self.assertNotEqual(g1.cache_key, g2.cache_key)

        ranker_tuned = FormulaQueryRankerService(db=self.db, policy={"query_ranker": {"length_alpha": 0.9}})
        g3 = ranker_tuned.rank_rewrites(parsed, mappings, t1)
        self.assertFalse(g3.cache_hit)

    def test_dag_cycle_detection_rejects_cyclic_stages(self) -> None:
        """Cyclic calculation dependency graph is rejected explicitly."""
        with self.assertRaises(ValueError):
            verify_pipeline_dag({"a": ["b"], "b": ["c"], "c": ["a"]})

    def test_empty_positive_queries_avoid_zero_division(self) -> None:
        """Queries with zero relevant positives emit EMPTY_POSITIVES without ZeroDivisionError."""
        cases = [
            QueryEvalCase("Q1", ("NIACINAMIDE", "RETINOL"), ()),
            QueryEvalCase("Q2", ("SALICYLIC ACID", "NIACINAMIDE"), ("SALICYLIC ACID",)),
            QueryEvalCase("Q3", ("RETINOL",), ()),
        ]
        report = self.ranker.evaluate_benchmark(cases, k=5)
        self.assertEqual(report.total_queries, 3)
        self.assertEqual(report.non_empty_queries, 1)
        self.assertEqual(report.empty_positive_queries, 2)
        self.assertEqual(report.per_query_status["Q1"], "EMPTY_POSITIVES")
        self.assertAlmostEqual(report.macro_recall_at_k, 1.0, places=6)

    def test_all_prohibited_nodes_produces_empty_paths_gracefully(self) -> None:
        """When every ingredient is prohibited, decoder yields empty paths and diagnostic tag."""
        parsed = self.parser.parse_query("氢醌 2% 精华", query_id="Q-ALL-BAN")
        mappings = [
            CanonicalMapping("SP-01", "氢醌", "氢醌", "HYDROQUINONE", "123-31-9", "EXACT_UNION_FIND", 1.0, 2.0),
        ]
        ticket = BlockTicket(
            "T-BAN",
            "ed-1",
            "dig-1",
            "leave_on",
            "BLOCKED",
            ("HYDROQUINONE",),
            (),
            (),
            (GuardVerdict("SP-01", "HYDROQUINONE", "123-31-9", 2.0, "BLOCKED", "R1", "PROHIBITED_INGREDIENT", 0.0),),
            ("PROHIBITED_INGREDIENT",),
        )
        graph = self.ranker.rank_rewrites(parsed, mappings, ticket)
        self.assertEqual(graph.ranked_paths, ())
        self.assertIn("NO_ALLOWED_REWRITE_NODES", graph.diagnostics)


if __name__ == "__main__":
    unittest.main()
