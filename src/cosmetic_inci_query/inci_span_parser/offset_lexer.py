"""NFKC, combining-mark, and emoji-safe lexer with exact original character offsets."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from cosmetic_inci_query.inci_span_parser.contracts import (
    ConcentrationHint,
    ParsedSpan,
    SpanParseError,
)

_CONC_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(-?\d+(?:\.\d+)?)\s*(%|ppm|mg/kg)\b|(?<![A-Za-z0-9_.])(-?\d+(?:\.\d+)?)\s*(%)",
    re.IGNORECASE,
)
_SPLIT_RE = re.compile(r"[+,;/|&、]+|\s{2,}")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9_.\-]+(?:\s+[\u4e00-\u9fffA-Za-z0-9_.\-]+)*")


@dataclass(frozen=True)
class OffsetMappedText:
    """Normalized text paired with per-character half-open original string ranges."""

    raw_text: str
    norm_text: str
    orig_starts: tuple[int, ...]
    orig_ends: tuple[int, ...]

    def to_raw_bounds(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        """Map a half-open [norm_start, norm_end) slice back to raw_text [start, end)."""
        if norm_start < 0 or norm_end <= norm_start or norm_end > len(self.norm_text):
            raise SpanParseError(
                "OFFSET_DEGENERATE",
                f"Invalid normalized bounds [{norm_start}, {norm_end}) for length {len(self.norm_text)}",
            )
        return self.orig_starts[norm_start], self.orig_ends[norm_end - 1]


def build_nfkc_offset_map(raw_query: str) -> OffsetMappedText:
    """Normalize raw_query with NFKC while maintaining exact character-level raw [start, end) offsets."""
    if not raw_query or not raw_query.strip():
        raise SpanParseError("EMPTY_QUERY", "Query string must contain non-whitespace characters")

    norm_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    for idx, ch in enumerate(raw_query):
        category = unicodedata.category(ch)
        if category in {"Cc", "Cf"}:
            if norm_chars and ends[-1] == idx:
                ends[-1] = idx + 1
            continue
        if unicodedata.combining(ch) > 0:
            if norm_chars and ends[-1] == idx:
                ends[-1] = idx + 1
            continue

        decomposed = unicodedata.normalize("NFKC", ch)
        filtered = "".join(c for c in decomposed if unicodedata.combining(c) == 0)
        if not filtered:
            if norm_chars and ends[-1] == idx:
                ends[-1] = idx + 1
            continue

        for sub_ch in filtered:
            # Replace bracket delimiters and emojis with single spaces while keeping exact index tracking
            if sub_ch in "()[]{}（）【】":
                norm_chars.append(" ")
            elif ord(sub_ch) > 0x1F000:
                norm_chars.append(" ")
            else:
                norm_chars.append(sub_ch)
            starts.append(idx)
            ends.append(idx + 1)

    norm_text = "".join(norm_chars)
    if not norm_text.strip():
        raise SpanParseError("EMPTY_QUERY", "Query contains only symbols or control characters")
    return OffsetMappedText(
        raw_text=raw_query,
        norm_text=norm_text,
        orig_starts=tuple(starts),
        orig_ends=tuple(ends),
    )


def detect_product_type(
    norm_text: str,
    explicit_type: str | None,
    rinse_keywords: tuple[str, ...],
    leave_keywords: tuple[str, ...],
    default_type: str = "leave_on",
) -> str:
    """Determine rinse_off vs leave_on product scope from explicit hint or text markers."""
    if explicit_type in {"leave_on", "rinse_off"}:
        return explicit_type
    lowered = norm_text.lower()
    for kw in rinse_keywords:
        if kw.lower() in lowered:
            return "rinse_off"
    for kw in leave_keywords:
        if kw.lower() in lowered:
            return "leave_on"
    return default_type


def extract_concentrations(
    mapped: OffsetMappedText,
    ppm_scale: float = 0.0001,
) -> tuple[list[ConcentrationHint], list[str]]:
    """Extract concentration literals and normalize ppm or mg/kg to percent w/w."""
    hints: list[ConcentrationHint] = []
    diagnostics: list[str] = []
    for match in _CONC_RE.finditer(mapped.norm_text):
        val_str = match.group(1) if match.group(1) is not None else match.group(3)
        unit = match.group(2) if match.group(2) is not None else match.group(4)
        if val_str is None or unit is None:
            continue
        val = float(val_str)
        unit_lower = unit.lower()
        percent_ww = val if unit_lower == "%" else val * ppm_scale
        raw_s, raw_e = mapped.to_raw_bounds(match.start(), match.end())
        if percent_ww < 0.0 or percent_ww > 100.0:
            diagnostics.append(f"INVALID_CONCENTRATION:{mapped.raw_text[raw_s:raw_e]}")
            continue
        hints.append(
            ConcentrationHint(
                raw_text=mapped.raw_text[raw_s:raw_e],
                value_raw=val,
                unit=unit_lower,
                percent_ww=round(percent_ww, 6),
                start=raw_s,
                end=raw_e,
            )
        )
    return hints, diagnostics


def scan_ingredient_spans(
    mapped: OffsetMappedText,
    concentrations: list[ConcentrationHint],
    rinse_keywords: tuple[str, ...],
    leave_keywords: tuple[str, ...],
) -> list[ParsedSpan]:
    """Segment normalized text into ingredient spans bound to nearest trailing concentration."""
    norm = mapped.norm_text
    # Mask concentration spans in norm coordinates so numbers don't become standalone ingredient terms
    masked = list(norm)
    conc_norm_ranges: list[tuple[int, int, ConcentrationHint]] = []
    for hint in concentrations:
        n_positions = [
            i for i, (s, e) in enumerate(zip(mapped.orig_starts, mapped.orig_ends))
            if s >= hint.start and e <= hint.end
        ]
        if n_positions:
            ns, ne = n_positions[0], n_positions[-1] + 1
            conc_norm_ranges.append((ns, ne, hint))
            for idx in range(ns, ne):
                masked[idx] = " "
    masked_str = "".join(masked)

    stop_words = {kw.lower() for kw in rinse_keywords} | {kw.lower() for kw in leave_keywords}
    # Split on clause separators first, then extract contiguous words
    raw_candidates: list[tuple[int, int, str]] = []
    pos = 0
    for segment in _SPLIT_RE.split(masked_str):
        if not segment:
            continue
        seg_start = masked_str.find(segment, pos)
        if seg_start == -1:
            continue
        pos = seg_start + len(segment)
        for tok_match in _TOKEN_RE.finditer(segment):
            t_start = seg_start + tok_match.start()
            t_end = seg_start + tok_match.end()
            token_text = tok_match.group(0).strip()
            if not token_text:
                continue
            # Strip trailing product-type modifier tokens if glued after space
            parts = token_text.split()
            while parts and parts[-1].lower() in stop_words:
                removed = parts.pop()
                t_end = masked_str.rfind(removed, t_start, t_end)
                token_text = " ".join(parts)
                t_end = t_start + len(token_text)
            while parts and parts[0].lower() in stop_words:
                removed = parts.pop(0)
                idx_after = masked_str.find(removed, t_start, t_end) + len(removed)
                while idx_after < t_end and masked_str[idx_after].isspace():
                    idx_after += 1
                t_start = idx_after
                token_text = " ".join(parts)
            if token_text and token_text.lower() not in stop_words and not token_text.isdigit():
                raw_candidates.append((t_start, t_end, token_text))

    spans: list[ParsedSpan] = []
    for idx, (ns, ne, norm_tok) in enumerate(raw_candidates):
        raw_s, raw_e = mapped.to_raw_bounds(ns, ne)
        attached: ConcentrationHint | None = None
        for cs, ce, hint in conc_norm_ranges:
            if ne <= cs and (cs - ne) <= 6:
                attached = hint
                break
        spans.append(
            ParsedSpan(
                span_id=f"SP-{idx + 1:02d}",
                raw_surface=mapped.raw_text[raw_s:raw_e],
                normalized_text=norm_tok,
                kind="INGREDIENT_TERM",
                start=raw_s,
                end=raw_e,
                concentration=attached,
            )
        )
    return spans
