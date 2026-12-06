"""Unit tests for inci_span_parser subpackage."""

from __future__ import annotations

import unittest

from cosmetic_inci_query.inci_span_parser import InciSpanParserService, SpanParseError


class TestInciSpanParser(unittest.TestCase):
    """Independent contract and offset-alignment tests for inci_span_parser."""

    def setUp(self) -> None:
        self.parser = InciSpanParserService()

    def test_nfkc_emoji_combining_offset_alignment(self) -> None:
        """NFKC full-width, combining diacritics, and emoji keep exact [start, end) raw slices."""
        raw = "🧪Ｎｉａｃｉｎａｍｉｄｅ\u0301 50000ppm ＋ ＶＢ３ 精华"
        res = self.parser.parse_query(raw, query_id="T-45")
        self.assertEqual(res.product_type, "leave_on")
        self.assertGreaterEqual(len(res.ingredient_terms), 2)
        first = res.ingredient_terms[0]
        self.assertEqual(res.slice_raw(first), "Ｎｉａｃｉｎａｍｉｄｅ\u0301")
        self.assertEqual(first.normalized_text, "Niacinamide")
        self.assertIsNotNone(first.concentration)
        self.assertAlmostEqual(first.concentration.percent_ww, 5.0, places=4)
        second = res.ingredient_terms[1]
        self.assertEqual(res.slice_raw(second), "ＶＢ３")

    def test_ligature_expansion_offset_bounds(self) -> None:
        """NFKC ligature expansion maps multi-char normalized span back to single raw char."""
        raw = "ﬁne-salicylic 1.5% 洁面"
        res = self.parser.parse_query(raw, query_id="T-LIG")
        self.assertEqual(res.product_type, "rinse_off")
        self.assertEqual(res.slice_raw(res.ingredient_terms[0]), "ﬁne-salicylic")
        self.assertEqual(res.ingredient_terms[0].normalized_text, "fine-salicylic")

    def test_ppm_and_mg_per_kg_unit_conversion(self) -> None:
        """Convert ppm and mg/kg concentrations accurately into % w/w."""
        raw = "维A醇 3000ppm + 水杨酸 5000mg/kg 面霜"
        res = self.parser.parse_query(raw)
        self.assertEqual(len(res.concentrations), 2)
        self.assertAlmostEqual(res.concentrations[0].percent_ww, 0.3, places=5)
        self.assertAlmostEqual(res.concentrations[1].percent_ww, 0.5, places=5)

    def test_empty_and_whitespace_rejected(self) -> None:
        """Empty or symbol-only queries raise SpanParseError with EMPTY_QUERY."""
        for bad in ("", "   \t\n ", "()[]"):
            with self.assertRaises(SpanParseError) as ctx:
                self.parser.parse_query(bad)
            self.assertEqual(ctx.exception.code, "EMPTY_QUERY")

    def test_invalid_negative_and_over_hundred_concentration(self) -> None:
        """Out-of-bounds negative or >100% concentrations emit INVALID_CONCENTRATION diagnostic."""
        raw = "烟酰胺 125% + 玻尿酸 -2% 精华"
        res = self.parser.parse_query(raw)
        self.assertEqual(len(res.concentrations), 0)
        self.assertTrue(any(d.startswith("INVALID_CONCENTRATION:") for d in res.diagnostics))

    def test_explicit_product_type_overrides_keywords(self) -> None:
        """Explicit product_type argument overrides lexical rinse-off/leave-on hints."""
        raw = "水杨酸 2.0% 洁面"
        res = self.parser.parse_query(raw, product_type="leave_on")
        self.assertEqual(res.product_type, "leave_on")
        self.assertEqual(len(res.ingredient_terms), 1)
        self.assertEqual(res.ingredient_terms[0].normalized_text, "水杨酸")


if __name__ == "__main__":
    unittest.main()
