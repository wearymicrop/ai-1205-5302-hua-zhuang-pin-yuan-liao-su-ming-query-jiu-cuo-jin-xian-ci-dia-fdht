"""Data contracts for cosmetic ingredient alias equivalence resolution."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class AliasEdge:
    """Undirected equivalence edge between two ingredient names or codes."""

    src: str
    dst: str
    src_tier: str = "COLLOQUIAL"
    dst_tier: str = "INCI"
    cas: str = ""


@dataclass(frozen=True)
class EquivClass:
    """Canonicalized equivalence cluster with deterministic representative."""

    representative: str
    representative_tier: str
    cas_numbers: tuple[str, ...]
    members: tuple[str, ...]
    has_cas_conflict: bool = False
    conflict_code: str = ""


@dataclass(frozen=True)
class CanonicalMapping:
    """Resolution outcome for a single parsed query span."""

    span_id: str
    raw_surface: str
    normalized_term: str
    canonical_inci: str
    primary_cas: str
    match_mode: str  # "EXACT_UNION_FIND" | "FUZZY_EDIT" | "UNRESOLVED"
    confidence: float
    percent_ww: float | None
    equiv_members: tuple[str, ...] = field(default_factory=tuple)
    diagnostics: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class AliasGraphStats:
    """Summary of Union-Find equivalence graph construction."""

    total_nodes: int
    total_classes: int
    cas_conflict_classes: int
    edge_count: int
