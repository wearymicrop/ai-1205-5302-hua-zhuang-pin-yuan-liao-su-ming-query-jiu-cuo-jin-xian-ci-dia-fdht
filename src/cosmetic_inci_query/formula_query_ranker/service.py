"""Service facade for INCI rewrite graph construction, caching, and IR evaluation."""

from __future__ import annotations

from typing import Any

from cosmetic_inci_query.alias_equiv_solver.contracts import CanonicalMapping
from cosmetic_inci_query.core.lexicon_db import LexiconWALDatabase, compute_payload_sha256
from cosmetic_inci_query.formula_query_ranker.beam_rewriter import (
    decode_constrained_beams,
    evaluate_ranking_cases,
    stable_logsumexp,
    stable_softmax,
    verify_pipeline_dag,
)
from cosmetic_inci_query.formula_query_ranker.contracts import (
    EvalMetricsReport,
    QueryEvalCase,
    RankedRewriteGraph,
    RewriteNode,
    RewritePath,
)
from cosmetic_inci_query.inci_span_parser.contracts import SpanParseResult
from cosmetic_inci_query.restricted_dose_guard.contracts import BlockTicket


class FormulaQueryRankerService:
    """Rank standard INCI rewrite paths with cache-digest invalidation and guard masking."""

    def __init__(
        self,
        db: LexiconWALDatabase | None = None,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.db = db
        self.policy = policy or {}
        cfg = self.policy.get("query_ranker", {})
        self.algo_version = str(self.policy.get("algo_version", "2026.12.5302-r1"))
        self.beam_width = int(cfg.get("beam_width", 4))
        self.max_steps = int(cfg.get("max_steps", 6))
        self.length_alpha = float(cfg.get("length_alpha", 0.65))
        self.repeat_ngram_size = int(cfg.get("repeat_ngram_size", 2))
        self.repeat_penalty = float(cfg.get("repeat_penalty", 4.5))
        self.logit_clamp = float(cfg.get("logit_clamp", 500.0))

    def policy_digest(self) -> str:
        """Compute deterministic hash of ranking policy and algorithm version."""
        return compute_payload_sha256(
            {
                "algo_version": self.algo_version,
                "beam_width": self.beam_width,
                "max_steps": self.max_steps,
                "length_alpha": self.length_alpha,
                "repeat_ngram_size": self.repeat_ngram_size,
                "repeat_penalty": self.repeat_penalty,
            }
        )

    def build_cache_key(
        self,
        normalized_query: str,
        product_type: str,
        edition_digest: str,
    ) -> str:
        """Bind rewrite cache key to query, edition_digest, and policy_hash."""
        return compute_payload_sha256(
            {
                "query": normalized_query,
                "product_type": product_type,
                "edition_digest": edition_digest,
                "policy_hash": self.policy_digest(),
            }
        )

    def rank_rewrites(
        self,
        parse_result: SpanParseResult,
        mappings: list[CanonicalMapping],
        ticket: BlockTicket,
        use_cache: bool = True,
    ) -> RankedRewriteGraph:
        """Construct and score standard INCI equivalence rewrite graph with cache checks."""
        verify_pipeline_dag(
            {
                "span_parser": ["alias_solver"],
                "alias_solver": ["dose_guard"],
                "dose_guard": ["query_ranker"],
                "query_ranker": [],
            }
        )
        p_hash = self.policy_digest()
        c_key = self.build_cache_key(parse_result.normalized_query, ticket.product_type, ticket.edition_digest)

        if use_cache and self.db is not None:
            cached = self.db.get_cached_rewrite(c_key)
            if (
                cached is not None
                and cached["edition_digest"] == ticket.edition_digest
                and cached["policy_hash"] == p_hash
            ):
                payload = cached["payload"]
                nodes = tuple(RewriteNode(**n) for n in payload["nodes"])
                paths = tuple(
                    RewritePath(
                        path_id=p["path_id"],
                        tokens=tuple(p["tokens"]),
                        node_states=tuple(p["node_states"]),
                        raw_log_score=p["raw_log_score"],
                        normalized_score=p["normalized_score"],
                        posterior_prob=p["posterior_prob"],
                        terminated_validly=p["terminated_validly"],
                    )
                    for p in payload["ranked_paths"]
                )
                return RankedRewriteGraph(
                    query_id=parse_result.query_id,
                    edition_id=ticket.edition_id,
                    edition_digest=ticket.edition_digest,
                    policy_hash=p_hash,
                    cache_key=c_key,
                    cache_hit=True,
                    nodes=nodes,
                    ranked_paths=paths,
                    diagnostics=tuple(payload.get("diagnostics", [])) + ("CACHE_HIT",),
                )

        verdict_by_span = {v.span_id: v for v in ticket.item_verdicts}
        # Hard block set derived from the guard's own blocked ingredients so a
        # prohibited rewrite can never enter the candidate pool even if a dosage
        # form rule tried to lower the ban's weight. This is the ranker-side
        # enforcement of the same invariant applied in the dose guard.
        blocked_labels = set(ticket.blocked_ingredients)
        nodes: list[RewriteNode] = []
        for idx, m in enumerate(mappings):
            gv = verdict_by_span.get(m.span_id)
            hard_blocked = m.canonical_inci in blocked_labels or (
                gv is not None and gv.verdict == "BLOCKED"
            )
            if hard_blocked or (gv is not None and gv.verdict == "DOSAGE_EXCEEDED"):
                state = "PROHIBITED_INCI"
                base_logit = -self.logit_clamp
            elif gv is not None and gv.verdict == "WARN_NEAR_LIMIT":
                state = "WARN_INCI"
                base_logit = 1.2 * max(m.confidence, 0.2) - 0.35
            else:
                state = "ALLOWED_INCI"
                base_logit = 2.5 * max(m.confidence, 0.25)
            clamped = max(-self.logit_clamp, min(self.logit_clamp, base_logit))
            nodes.append(
                RewriteNode(
                    node_id=f"ND-{idx + 1:02d}",
                    label=m.canonical_inci,
                    node_state=state,
                    source_span_id=m.span_id,
                    log_score=round(clamped, 6),
                )
            )

        paths, diags = decode_constrained_beams(
            candidate_nodes=nodes,
            beam_width=self.beam_width,
            max_steps=self.max_steps,
            length_alpha=self.length_alpha,
            repeat_ngram_size=self.repeat_ngram_size,
            repeat_penalty=self.repeat_penalty,
        )
        # Defense in depth: never emit a path that releases a blocked ingredient.
        leaked = sorted({tok for path in paths for tok in path.tokens if tok in blocked_labels})
        if leaked:
            raise RuntimeError(f"Prohibited ingredient leaked into rewrite paths: {leaked}")
        if use_cache and self.db is not None:
            self.db.put_cached_rewrite(
                cache_key=c_key,
                edition_id=ticket.edition_id,
                edition_digest=ticket.edition_digest,
                policy_hash=p_hash,
                payload={
                    "nodes": [n.__dict__ for n in nodes],
                    "ranked_paths": [
                        {
                            "path_id": p.path_id,
                            "tokens": list(p.tokens),
                            "node_states": list(p.node_states),
                            "raw_log_score": p.raw_log_score,
                            "normalized_score": p.normalized_score,
                            "posterior_prob": p.posterior_prob,
                            "terminated_validly": p.terminated_validly,
                        }
                        for p in paths
                    ],
                    "diagnostics": diags,
                },
            )
            diags.append("CACHE_STORED")

        return RankedRewriteGraph(
            query_id=parse_result.query_id,
            edition_id=ticket.edition_id,
            edition_digest=ticket.edition_digest,
            policy_hash=p_hash,
            cache_key=c_key,
            cache_hit=False,
            nodes=tuple(nodes),
            ranked_paths=tuple(paths),
            diagnostics=tuple(diags),
        )

    def normalize_logits(self, logits: list[float]) -> dict[str, Any]:
        """Compute LogSumExp and Softmax probabilities safely under extreme inputs."""
        lse = stable_logsumexp(logits)
        probs = stable_softmax(logits)
        return {"logsumexp": lse, "probabilities": probs}

    def evaluate_benchmark(self, cases: list[QueryEvalCase], k: int = 5) -> EvalMetricsReport:
        """Evaluate offline IR ranking metrics across test queries."""
        return evaluate_ranking_cases(cases, k=k)
