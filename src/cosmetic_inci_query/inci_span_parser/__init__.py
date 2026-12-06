"""Character-exact cosmetic INCI query span parser subpackage."""

from cosmetic_inci_query.inci_span_parser.contracts import (
    ConcentrationHint,
    ParsedSpan,
    SpanParseError,
    SpanParseResult,
)
from cosmetic_inci_query.inci_span_parser.service import InciSpanParserService

__all__ = [
    "ConcentrationHint",
    "InciSpanParserService",
    "ParsedSpan",
    "SpanParseError",
    "SpanParseResult",
]
