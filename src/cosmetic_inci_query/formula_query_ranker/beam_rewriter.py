"""Numerically stable LogSumExp, constrained beam search, cache invalidation, and IR metrics."""

from __future__ import annotations

import math
from dataclasses import dataclass

from cosmetic_inci_query.formula_query_ranker.contracts import (
    EvalMetricsReport,
    QueryEvalCase,
    RewriteNode,
    RewritePath,
)

# Legal state transition mask preventing PROHIBITED_INCI from entering active rewrite paths
LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "START": {"ALLOWED_INCI", "WARN_INCI"},
    "ALLOWED_INCI": {"ALLOWED_INCI", "WARN_INCI", "END"},
    "WARN_INCI": {"ALLOWED_INCI", "WARN_INCI", "END"},
    "PROHIBITED_INCI": set(),
    "END": set(),
}


def stable_logsumexp(logits: list[float]) -> float:
    """Compute log(sum(exp(x))) with max-shift stability under extreme +/-500 logits."""
    if not logits:
        raise ValueError("stable_logsumexp requires at least one logit")
    max_val = max(logits)
    if math.isinf(max_val):
        return max_val
    acc = sum(math.exp(x - max_val) for x in logits)
    return max_val + math.log(acc)


def stable_softmax(logits: list[float]) -> list[float]:
    """Compute numerically stable probability distribution without NaN or Inf overflow."""
    if not logits:
        return []
    lse = stable_logsumexp(logits)
    probs = [math.exp(x - lse) for x in logits]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        uniform = 1.0 / len(logits)
        return [uniform for _ in logits]
    return [p / total for p in probs]


@dataclass(frozen=True)
class _BeamState:
    tokens: tuple[str, ...]
    states: tuple[str, ...]
    raw_score: float
    last_state: str


def has_repeated_ngram(tokens: tuple[str, ...], candidate: str, n: int) -> bool:
    """Check whether appending candidate creates a duplicate n-gram loop."""
    if n <= 1:
        return candidate in tokens
    seq = tokens + (candidate,)
    if len(seq) < n:
        return False
    tail = seq[-n:]
    for i in range(len(seq) - n):
        if seq[i:i + n] == tail:
            return True
    return False


def decode_constrained_beams(
    candidate_nodes: list[RewriteNode],
    beam_width: int = 4,
    max_steps: int = 6,
    length_alpha: float = 0.65,
    repeat_ngram_size: int = 2,
    repeat_penalty: float = 4.5,
) -> tuple[list[RewritePath], list[str]]:
    """Run length-normalized beam search with transition masks and repeat n-gram blocking."""
    diagnostics: list[str] = []
    eligible = [n for n in candidate_nodes if n.node_state != "PROHIBITED_INCI"]
    blocked = [n for n in candidate_nodes if n.node_state == "PROHIBITED_INCI"]
    if blocked:
        diagnostics.append(f"MASKED_PROHIBITED_NODES:{len(blocked)}")
    if not eligible:
        diagnostics.append("NO_ALLOWED_REWRITE_NODES")
        return [], diagnostics

    beams: list[_BeamState] = [_BeamState(tokens=(), states=("START",), raw_score=0.0, last_state="START")]
    completed: list[_BeamState] = []

    target_steps = min(max_steps, len(eligible))
    for _step in range(target_steps):
        next_beams: list[_BeamState] = []
        for beam in beams:
            allowed_next_states = LEGAL_TRANSITIONS.get(beam.last_state, set())
            for node in eligible:
                if node.node_state not in allowed_next_states:
                    continue
                if node.label in beam.tokens:
                    continue
                penalty = repeat_penalty if has_repeated_ngram(beam.tokens, node.label, repeat_ngram_size) else 0.0
                next_beams.append(
                    _BeamState(
                        tokens=beam.tokens + (node.label,),
                        states=beam.states + (node.node_state,),
                        raw_score=beam.raw_score + node.log_score - penalty,
                        last_state=node.node_state,
                    )
                )
            if beam.tokens and "END" in allowed_next_states:
                completed.append(
                    _BeamState(
                        tokens=beam.tokens,
                        states=beam.states + ("END",),
                        raw_score=beam.raw_score,
                        last_state="END",
                    )
                )
        if not next_beams:
            break
        next_beams.sort(
            key=lambda b: b.raw_score / (max(len(b.tokens), 1) ** length_alpha),
            reverse=True,
        )
        beams = next_beams[:beam_width]

    for beam in beams:
        if beam.tokens and "END" in LEGAL_TRANSITIONS.get(beam.last_state, set()):
            completed.append(
                _BeamState(
                    tokens=beam.tokens,
                    states=beam.states + ("END",),
                    raw_score=beam.raw_score,
                    last_state="END",
                )
            )

    # Deduplicate by token tuple keeping best raw_score
    best_by_tokens: dict[tuple[str, ...], _BeamState] = {}
    for b in completed:
        prev = best_by_tokens.get(b.tokens)
        if prev is None or b.raw_score > prev.raw_score:
            best_by_tokens[b.tokens] = b

    unique_beams = list(best_by_tokens.values())
    if not unique_beams:
        return [], diagnostics

    norm_scores = [b.raw_score / (max(len(b.tokens), 1) ** length_alpha) for b in unique_beams]
    order = sorted(range(len(unique_beams)), key=lambda i: norm_scores[i], reverse=True)[:beam_width]
    top_beams = [unique_beams[i] for i in order]
    top_norm = [norm_scores[i] for i in order]
    probs = stable_softmax(top_norm)

    paths: list[RewritePath] = []
    for idx, (beam, nscore, prob) in enumerate(zip(top_beams, top_norm, probs), start=1):
        paths.append(
            RewritePath(
                path_id=f"RW-{idx:02d}",
                tokens=beam.tokens,
                node_states=beam.states,
                raw_log_score=round(beam.raw_score, 6),
                normalized_score=round(nscore, 6),
                posterior_prob=round(prob, 6),
                terminated_validly=(beam.states[0] == "START" and beam.states[-1] == "END"),
            )
        )
    return paths, diagnostics


def verify_pipeline_dag(edges: dict[str, list[str]]) -> list[str]:
    """Verify rewrite stage dependencies form a strict DAG; return topological order or raise."""
    state: dict[str, int] = {}
    order: list[str] = []

    def dfs(node: str, trail: list[str]) -> None:
        mark = state.get(node, 0)
        if mark == 1:
            idx = trail.index(node)
            raise ValueError("Cycle detected in rewrite pipeline: " + " -> ".join(trail[idx:] + [node]))
        if mark == 2:
            return
        state[node] = 1
        trail.append(node)
        for nxt in sorted(edges.get(node, ())):
            dfs(nxt, trail)
        trail.pop()
        state[node] = 2
        order.append(node)

    for key in sorted(edges):
        if state.get(key, 0) == 0:
            dfs(key, [])
    return list(reversed(order))


def evaluate_ranking_cases(cases: list[QueryEvalCase], k: int = 5) -> EvalMetricsReport:
    """Compute Recall@K, MRR, NDCG@K, and Micro-F1 with zero-division protection on empty positives."""
    if k <= 0:
        raise ValueError("k must be positive")
    per_status: dict[str, str] = {}
    recalls: list[float] = []
    mrrs: list[float] = []
    ndcgs: list[float] = []
    tp_total = 0
    fp_total = 0
    fn_total = 0
    empty_count = 0

    for case in cases:
        pos_set = set(case.positives)
        top_k = list(case.predicted[:k])
        if not pos_set:
            empty_count += 1
            per_status[case.query_id] = "EMPTY_POSITIVES"
            continue

        per_status[case.query_id] = "EVALUATED"
        hits = [1 if item in pos_set else 0 for item in top_k]
        hit_sum = sum(hits)
        recalls.append(hit_sum / len(pos_set))

        rr = 0.0
        for rank, flag in enumerate(hits, start=1):
            if flag:
                rr = 1.0 / rank
                break
        mrrs.append(rr)

        dcg = sum(flag / math.log2(rank + 1) for rank, flag in enumerate(hits, start=1))
        ideal_len = min(len(pos_set), k)
        idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_len + 1))
        ndcgs.append((dcg / idcg) if idcg > 0 else 0.0)

        tp = len(set(top_k) & pos_set)
        fp = len(set(top_k) - pos_set)
        fn = len(pos_set - set(top_k))
        tp_total += tp
        fp_total += fp
        fn_total += fn

    non_empty = len(cases) - empty_count
    macro_recall = (sum(recalls) / non_empty) if non_empty > 0 else 0.0
    macro_mrr = (sum(mrrs) / non_empty) if non_empty > 0 else 0.0
    macro_ndcg = (sum(ndcgs) / non_empty) if non_empty > 0 else 0.0
    denom = 2 * tp_total + fp_total + fn_total
    micro_f1 = ((2.0 * tp_total) / denom) if denom > 0 else 0.0

    return EvalMetricsReport(
        total_queries=len(cases),
        non_empty_queries=non_empty,
        empty_positive_queries=empty_count,
        macro_recall_at_k=round(macro_recall, 6),
        macro_mrr=round(macro_mrr, 6),
        macro_ndcg_at_k=round(macro_ndcg, 6),
        micro_f1=round(micro_f1, 6),
        per_query_status=per_status,
    )
