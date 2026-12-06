"""Service facade for cosmetic INCI span parsing."""

from __future__ import annotations

from typing import Any

from cosmetic_inci_query.inci_span_parser.contracts import SpanParseError, SpanParseResult
from cosmetic_inci_query.inci_span_parser.offset_lexer import (
    build_nfkc_offset_map,
    detect_product_type,
    extract_concentrations,
    scan_ingredient_spans,
)


class InciSpanParserService:
    """Parse raw formulator queries into character-exact spans and normalized concentrations."""

    def __init__(self, policy: dict[str, Any] | None = None) -> None:
        cfg = (policy or {}).get("span_parser", {})
        self.max_query_chars = int(cfg.get("max_query_chars", 512))
        self.default_product_type = str(cfg.get("default_product_type", "leave_on"))
        self.rinse_keywords = tuple(
            cfg.get("rinse_off_keywords", ["洁面", "洗面奶", "洗发水", "沐浴露", "rinse-off", "cleanser"])
        )
        self.leave_keywords = tuple(
            cfg.get("leave_on_keywords", ["精华", "面霜", "乳液", "防晒", "leave-on", "serum", "cream"])
        )
        self.ppm_scale = float(cfg.get("ppm_to_percent_scale", 0.0001))

    def parse_query(
        self,
        raw_query: str,
        query_id: str = "Q-ADHOC",
        product_type: str | None = None,
    ) -> SpanParseResult:
        """Tokenize raw_query and align every normalized span to raw_query[start:end]."""
        if len(raw_query) > self.max_query_chars:
            raise SpanParseError(
                "QUERY_TOO_LONG",
                f"Query length {len(raw_query)} exceeds max_query_chars={self.max_query_chars}",
            )
        mapped = build_nfkc_offset_map(raw_query)
        resolved_type = detect_product_type(
            mapped.norm_text,
            product_type,
            self.rinse_keywords,
            self.leave_keywords,
            self.default_product_type,
        )
        concs, diagnostics = extract_concentrations(mapped, ppm_scale=self.ppm_scale)
        ingredient_spans = scan_ingredient_spans(
            mapped,
            concs,
            self.rinse_keywords,
            self.leave_keywords,
        )
        if not ingredient_spans:
            diagnostics.append("NO_INGREDIENT_SPANS")
        return SpanParseResult(
            query_id=query_id,
            raw_query=raw_query,
            normalized_query=" ".join(mapped.norm_text.split()),
            product_type=resolved_type,
            spans=tuple(ingredient_spans),
            ingredient_terms=tuple(ingredient_spans),
            concentrations=tuple(concs),
            diagnostics=tuple(diagnostics),
        )
