"""Service facade for alias equivalence graph construction and span canonicalization."""

from __future__ import annotations

from typing import Any

from cosmetic_inci_query.alias_equiv_solver.contracts import (
    AliasEdge,
    AliasGraphStats,
    CanonicalMapping,
    EquivClass,
)
from cosmetic_inci_query.alias_equiv_solver.union_find_graph import (
    CanonicalUnionFind,
    fuzzy_match_term,
    normalize_alias_key,
)
from cosmetic_inci_query.inci_span_parser.contracts import SpanParseResult


class AliasEquivSolverService:
    """Resolve colloquial cosmetic ingredient terms to standard INCI equivalence classes."""

    def __init__(
        self,
        edges: list[AliasEdge] | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        cfg = (policy or {}).get("alias_solver", {})
        self.min_jaccard = float(cfg.get("fuzzy_min_jaccard", 0.42))
        self.max_edit = int(cfg.get("max_edit_distance", 2))
        self.tier_order = list(cfg.get("canonical_tier_order", ["CAS", "INCI", "CN_STD", "TRADE", "COLLOQUIAL"]))
        self._uf = CanonicalUnionFind(tier_order=self.tier_order)
        self._classes: dict[str, EquivClass] = {}
        self._member_to_rep: dict[str, str] = {}
        if edges:
            self.ingest_edges(edges)

    @classmethod
    def from_edge_dicts(
        cls,
        edge_dicts: list[dict[str, Any]],
        policy: dict[str, Any] | None = None,
    ) -> AliasEquivSolverService:
        """Build solver directly from JSON edge records."""
        edges = [
            AliasEdge(
                src=str(item["src"]),
                dst=str(item["dst"]),
                src_tier=str(item.get("src_tier", "COLLOQUIAL")),
                dst_tier=str(item.get("dst_tier", "INCI")),
                cas=str(item.get("cas", "")),
            )
            for item in edge_dicts
        ]
        return cls(edges=edges, policy=policy)

    def ingest_edges(self, edges: list[AliasEdge]) -> AliasGraphStats:
        """Insert alias edges into Union-Find and rebuild deterministic class tables."""
        for edge in edges:
            self._uf.union(edge)
        self._classes = self._uf.build_classes()
        self._member_to_rep = {
            member: rep
            for rep, eq_cls in self._classes.items()
            for member in eq_cls.members
        }
        return self._uf.stats(self._classes)

    def classes(self) -> dict[str, EquivClass]:
        """Return canonical equivalence classes keyed by representative."""
        return dict(self._classes)

    def resolve_term(
        self,
        term: str,
        span_id: str = "SP-00",
        raw_surface: str | None = None,
        percent_ww: float | None = None,
    ) -> CanonicalMapping:
        """Resolve a single term to its canonical INCI representative."""
        norm = normalize_alias_key(term)
        surface = raw_surface if raw_surface is not None else term
        if norm in self._member_to_rep:
            rep = self._member_to_rep[norm]
            eq_cls = self._classes[rep]
            diags = (eq_cls.conflict_code,) if eq_cls.has_cas_conflict else ()
            return CanonicalMapping(
                span_id=span_id,
                raw_surface=surface,
                normalized_term=norm,
                canonical_inci=eq_cls.representative,
                primary_cas=eq_cls.cas_numbers[0] if eq_cls.cas_numbers else "",
                match_mode="EXACT_UNION_FIND",
                confidence=1.0,
                percent_ww=percent_ww,
                equiv_members=eq_cls.members,
                diagnostics=diags,
            )

        matched_alias, score = fuzzy_match_term(
            norm,
            list(self._member_to_rep.keys()),
            min_jaccard=self.min_jaccard,
            max_edit=self.max_edit,
        )
        if matched_alias is not None:
            rep = self._member_to_rep[matched_alias]
            eq_cls = self._classes[rep]
            diags = ("FUZZY_CORRECTED",) + ((eq_cls.conflict_code,) if eq_cls.has_cas_conflict else ())
            return CanonicalMapping(
                span_id=span_id,
                raw_surface=surface,
                normalized_term=norm,
                canonical_inci=eq_cls.representative,
                primary_cas=eq_cls.cas_numbers[0] if eq_cls.cas_numbers else "",
                match_mode="FUZZY_EDIT",
                confidence=score,
                percent_ww=percent_ww,
                equiv_members=eq_cls.members,
                diagnostics=diags,
            )

        return CanonicalMapping(
            span_id=span_id,
            raw_surface=surface,
            normalized_term=norm,
            canonical_inci=norm,
            primary_cas="",
            match_mode="UNRESOLVED",
            confidence=0.0,
            percent_ww=percent_ww,
            equiv_members=(),
            diagnostics=("UNRESOLVED_ALIAS",),
        )

    def resolve_parse_result(self, parse_result: SpanParseResult) -> list[CanonicalMapping]:
        """Resolve all parsed ingredient spans from InciSpanParserService."""
        return [
            self.resolve_term(
                term=span.normalized_text,
                span_id=span.span_id,
                raw_surface=span.raw_surface,
                percent_ww=span.concentration.percent_ww if span.concentration else None,
            )
            for span in parse_result.ingredient_terms
        ]
