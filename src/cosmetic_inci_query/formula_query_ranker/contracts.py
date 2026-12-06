"""Data contracts for INCI equivalence rewrite graphs, beam decoding, and IR metrics."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RewriteNode:
    """Node in the INCI standard equivalence rewrite graph."""

    node_id: str
    label: str
    node_state: str  # "START" | "ALLOWED_INCI" | "WARN_INCI" | "PROHIBITED_INCI" | "END"
    source_span_id: str
    log_score: float


@dataclass(frozen=True)
class RewritePath:
    """Single decoded path in the equivalence rewrite graph."""

    path_id: str
    tokens: tuple[str, ...]
    node_states: tuple[str, ...]
    raw_log_score: float
    normalized_score: float
    posterior_prob: float
    terminated_validly: bool


@dataclass(frozen=True)
class RankedRewriteGraph:
    """Ranked rewrite graph and cache provenance for a cosmetic formula query."""

    query_id: str
    edition_id: str
    edition_digest: str
    policy_hash: str
    cache_key: str
    cache_hit: bool
    nodes: tuple[RewriteNode, ...]
    ranked_paths: tuple[RewritePath, ...]
    diagnostics: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class QueryEvalCase:
    """Offline ranking evaluation item with predicted INCI list and relevant positives."""

    query_id: str
    predicted: tuple[str, ...]
    positives: tuple[str, ...]


@dataclass(frozen=True)
class EvalMetricsReport:
    """Aggregated IR metrics safely handling empty-positive imbalance cases."""

    total_queries: int
    non_empty_queries: int
    empty_positive_queries: int
    macro_recall_at_k: float
    macro_mrr: float
    macro_ndcg_at_k: float
    micro_f1: float
    per_query_status: dict[str, str]
