"""Data contracts for character-exact cosmetic query span parsing."""

from __future__ import annotations

from dataclasses import dataclass, field


class SpanParseError(Exception):
    """Raised when a raw cosmetic query violates structural input invariants."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ConcentrationHint:
    """Normalized ingredient concentration attached to a parsed span."""

    raw_text: str
    value_raw: float
    unit: str
    percent_ww: float
    start: int
    end: int


@dataclass(frozen=True)
class ParsedSpan:
    """Single parsed ingredient or modifier span with exact raw [start, end) offsets."""

    span_id: str
    raw_surface: str
    normalized_text: str
    kind: str  # "INGREDIENT_TERM" | "PRODUCT_TYPE" | "CONCENTRATION"
    start: int
    end: int
    concentration: ConcentrationHint | None = None


@dataclass(frozen=True)
class SpanParseResult:
    """Complete output of parsing a formulator's cosmetic query."""

    query_id: str
    raw_query: str
    normalized_query: str
    product_type: str
    spans: tuple[ParsedSpan, ...]
    ingredient_terms: tuple[ParsedSpan, ...]
    concentrations: tuple[ConcentrationHint, ...]
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def slice_raw(self, span: ParsedSpan) -> str:
        """Recover the exact substring from the original raw_query using span offsets."""
        return self.raw_query[span.start:span.end]
