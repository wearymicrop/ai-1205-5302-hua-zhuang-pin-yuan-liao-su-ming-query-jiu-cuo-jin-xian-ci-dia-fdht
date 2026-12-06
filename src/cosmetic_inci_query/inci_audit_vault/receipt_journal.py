"""Audit receipt construction, cross-module digest checks, and atomic JSON export."""

from __future__ import annotations

import json
import os
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from cosmetic_inci_query.alias_equiv_solver.contracts import CanonicalMapping
from cosmetic_inci_query.canary_lexicon_ctrl.contracts import SwitchDecision
from cosmetic_inci_query.core.lexicon_db import compute_payload_sha256
from cosmetic_inci_query.formula_query_ranker.contracts import RankedRewriteGraph
from cosmetic_inci_query.inci_audit_vault.contracts import (
    PropagationTrace,
    ReconcileSummary,
)
from cosmetic_inci_query.inci_span_parser.contracts import SpanParseResult
from cosmetic_inci_query.restricted_dose_guard.contracts import BlockTicket


def verify_propagation_alignment(
    decision: SwitchDecision,
    ticket: BlockTicket,
    rewrite_graph: RankedRewriteGraph,
) -> PropagationTrace:
    """Confirm routed edition digest matches guard ticket and ranker output."""
    aligned = (
        decision.selected_edition_id == ticket.edition_id == rewrite_graph.edition_id
        and decision.selected_digest == ticket.edition_digest == rewrite_graph.edition_digest
    )
    return PropagationTrace(
        routed_edition_id=decision.selected_edition_id,
        routed_digest=decision.selected_digest,
        snapshot_digest=ticket.edition_digest,
        ticket_digest=ticket.edition_digest,
        ranker_digest=rewrite_graph.edition_digest,
        digests_aligned=aligned,
    )


def assemble_receipt_dict(
    receipt_id: str,
    parse_result: SpanParseResult,
    mappings: list[CanonicalMapping],
    decision: SwitchDecision,
    ticket: BlockTicket,
    rewrite_graph: RankedRewriteGraph,
    propagation: PropagationTrace,
) -> dict[str, Any]:
    """Assemble deterministic JSON-serializable audit receipt dictionary."""
    top_tokens = list(rewrite_graph.ranked_paths[0].tokens) if rewrite_graph.ranked_paths else []
    diags = list(parse_result.diagnostics) + list(rewrite_graph.diagnostics)
    for m in mappings:
        diags.extend(m.diagnostics)
    if not propagation.digests_aligned:
        diags.append("EDITION_DIGEST_DRIFT")

    return {
        "receipt_id": receipt_id,
        "query_id": parse_result.query_id,
        "formulator_id": decision.formulator_id,
        "raw_query": parse_result.raw_query,
        "product_type": ticket.product_type,
        "edition_id": ticket.edition_id,
        "edition_digest": ticket.edition_digest,
        "is_canary": decision.is_canary,
        "verdict": ticket.overall_verdict,
        "blocked_ingredients": list(ticket.blocked_ingredients),
        "exceeded_ingredients": list(ticket.exceeded_ingredients),
        "synergy_violations": list(ticket.synergy_violations),
        "top_rewrite_tokens": top_tokens,
        "cache_hit": rewrite_graph.cache_hit,
        "cache_key": rewrite_graph.cache_key,
        "policy_hash": rewrite_graph.policy_hash,
        "conflict_level": ticket.conflict_level,
        "release_blocked": ticket.release_blocked,
        "rule_conflicts": [
            {
                "conflict_id": c.conflict_id,
                "conflict_level": c.conflict_level,
                "reason_code": c.reason_code,
                "inci_name": c.inci_name,
                "cas": c.cas,
                "product_scope": c.product_scope,
                "rule_ids": list(c.rule_ids),
                "detail": c.detail,
                "blocks_release": c.blocks_release,
            }
            for c in ticket.rule_conflicts
        ],
        "propagation": {
            "routed_edition_id": propagation.routed_edition_id,
            "routed_digest": propagation.routed_digest,
            "ticket_digest": propagation.ticket_digest,
            "ranker_digest": propagation.ranker_digest,
            "digests_aligned": propagation.digests_aligned,
        },
        "spans": [
            {
                "span_id": sp.span_id,
                "start": sp.start,
                "end": sp.end,
                "raw_surface": sp.raw_surface,
                "normalized": sp.normalized_text,
            }
            for sp in parse_result.ingredient_terms
        ],
        "resolved": [
            {
                "span_id": m.span_id,
                "canonical_inci": m.canonical_inci,
                "cas": m.primary_cas,
                "match_mode": m.match_mode,
                "percent_ww": m.percent_ww,
            }
            for m in mappings
        ],
        "diagnostics": sorted(set(diags)),
    }


def build_reconcile_summary(rows: list[dict[str, Any]]) -> ReconcileSummary:
    """Verify stored SHA-256 payload integrity and summarize verdicts across receipts."""
    blocked = 0
    exceeded = 0
    passed = 0
    mismatches = 0
    ed_counts: Counter[str] = Counter()

    for row in rows:
        payload = json.loads(str(row["receipt_json"]))
        expected_sha = compute_payload_sha256(payload)
        if expected_sha != str(row["payload_sha256"]):
            mismatches += 1
        if not payload.get("propagation", {}).get("digests_aligned", False):
            mismatches += 1
        verdict = str(row["verdict"])
        if verdict == "BLOCKED":
            blocked += 1
        elif verdict == "DOSAGE_EXCEEDED":
            exceeded += 1
        else:
            passed += 1
        ed_counts[str(row["edition_id"])] += 1

    return ReconcileSummary(
        total_receipts=len(rows),
        blocked_count=blocked,
        exceeded_count=exceeded,
        passed_count=passed,
        digest_mismatch_count=mismatches,
        edition_distribution=dict(sorted(ed_counts.items())),
        integrity_ok=(mismatches == 0),
    )


def write_atomic_json(path: str | Path, data: Any) -> Path:
    """Atomically write JSON document using temporary file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_inci_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target
