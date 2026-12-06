"""Service facade for persistent cosmetic INCI audit receipts and reconciliation."""

from __future__ import annotations

import json
from pathlib import Path

from cosmetic_inci_query.alias_equiv_solver.contracts import CanonicalMapping
from cosmetic_inci_query.canary_lexicon_ctrl.contracts import SwitchDecision
from cosmetic_inci_query.core.lexicon_db import CosmeticDomainError, LexiconWALDatabase
from cosmetic_inci_query.formula_query_ranker.contracts import RankedRewriteGraph
from cosmetic_inci_query.inci_audit_vault.contracts import AuditReceipt, ReconcileSummary
from cosmetic_inci_query.inci_audit_vault.receipt_journal import (
    assemble_receipt_dict,
    build_reconcile_summary,
    verify_propagation_alignment,
    write_atomic_json,
)
from cosmetic_inci_query.inci_span_parser.contracts import SpanParseResult
from cosmetic_inci_query.restricted_dose_guard.contracts import BlockTicket


class InciAuditVaultService:
    """Persist, verify, and export auditable INCI rewrite and blocking receipts."""

    def __init__(self, db: LexiconWALDatabase) -> None:
        self.db = db

    def record_receipt(
        self,
        receipt_id: str,
        parse_result: SpanParseResult,
        mappings: list[CanonicalMapping],
        decision: SwitchDecision,
        ticket: BlockTicket,
        rewrite_graph: RankedRewriteGraph,
    ) -> AuditReceipt:
        """Verify cross-module edition digest alignment and persist audit receipt in WAL."""
        propagation = verify_propagation_alignment(decision, ticket, rewrite_graph)
        if not propagation.digests_aligned:
            raise CosmeticDomainError(
                "EDITION_DIGEST_DRIFT",
                "Cross-module edition digest mismatch between canary router, guard ticket, and ranker",
            )
        payload = assemble_receipt_dict(
            receipt_id=receipt_id,
            parse_result=parse_result,
            mappings=mappings,
            decision=decision,
            ticket=ticket,
            rewrite_graph=rewrite_graph,
            propagation=propagation,
        )
        sha = self.db.save_audit_receipt(payload)
        return AuditReceipt(
            receipt_id=receipt_id,
            query_id=parse_result.query_id,
            formulator_id=decision.formulator_id,
            raw_query=parse_result.raw_query,
            product_type=ticket.product_type,
            edition_id=ticket.edition_id,
            edition_digest=ticket.edition_digest,
            verdict=ticket.overall_verdict,
            blocked_ingredients=ticket.blocked_ingredients,
            exceeded_ingredients=ticket.exceeded_ingredients,
            top_rewrite_tokens=tuple(payload["top_rewrite_tokens"]),
            cache_hit=rewrite_graph.cache_hit,
            propagation=propagation,
            payload_sha256=sha,
            diagnostics=tuple(payload["diagnostics"]),
            conflict_level=ticket.conflict_level,
            release_blocked=ticket.release_blocked,
            rule_conflicts=ticket.rule_conflicts,
        )

    def reconcile_edition(self, edition_id: str | None = None) -> ReconcileSummary:
        """Verify stored receipt hashes and summarize verdict counts."""
        rows = self.db.list_audit_receipts(edition_id=edition_id)
        return build_reconcile_summary(rows)

    def export_receipts_json(self, output_path: str | Path, edition_id: str | None = None) -> Path:
        """Atomically export stored audit receipts and summary to a JSON file."""
        rows = self.db.list_audit_receipts(edition_id=edition_id)
        summary = build_reconcile_summary(rows)
        bundle = {
            "summary": summary.__dict__,
            "receipts": [json.loads(str(r["receipt_json"])) for r in rows],
        }
        return write_atomic_json(output_path, bundle)
