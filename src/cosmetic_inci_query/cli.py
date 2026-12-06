"""Structured JSON CLI for cosmetic INCI alias query rewrite and canary lexicon governance."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from cosmetic_inci_query.alias_equiv_solver import AliasEdge, AliasEquivSolverService
from cosmetic_inci_query.banlist_vocab_store import BanlistVocabStoreService
from cosmetic_inci_query.canary_lexicon_ctrl import CanaryLexiconCtrlService, ReleaseGateError, StaleEditionError
from cosmetic_inci_query.core import CosmeticDomainError, LexiconWALDatabase, load_policy_config
from cosmetic_inci_query.formula_query_ranker import FormulaQueryRankerService, QueryEvalCase
from cosmetic_inci_query.inci_audit_vault import InciAuditVaultService
from cosmetic_inci_query.inci_span_parser import InciSpanParserService
from cosmetic_inci_query.restricted_dose_guard import RestrictedDoseGuardService


def _default_data_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _default_db_path() -> Path:
    env = os.environ.get("COSMETIC_DB_PATH")
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "cosmetic_inci_query_cli.db"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class CosmeticPipelineContext:
    """Bundled service graph initialized from WAL DB, policy, and sample alias edges."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        sample_dir: str | Path | None = None,
    ) -> None:
        self.policy = load_policy_config(policy_path)
        self.db = LexiconWALDatabase(db_path)
        self.data_dir = Path(sample_dir) if sample_dir else _default_data_dir()

        queries_doc = _load_json(self.data_dir / "cosmetic_queries.json")
        editions_doc = _load_json(self.data_dir / "banlist_editions.json")

        self.span_parser = InciSpanParserService(policy=self.policy)
        self.alias_solver = AliasEquivSolverService.from_edge_dicts(
            queries_doc["alias_edges"], policy=self.policy
        )
        self.canary_ctrl = CanaryLexiconCtrlService(db=self.db, policy=self.policy)
        self.vocab_store = BanlistVocabStoreService(db=self.db, canary_ctrl=self.canary_ctrl)
        if not self.db.list_editions():
            self.vocab_store.seed_editions_from_dicts(editions_doc["editions"])
        self.dose_guard = RestrictedDoseGuardService(vocab_store=self.vocab_store, policy=self.policy)
        self.query_ranker = FormulaQueryRankerService(db=self.db, policy=self.policy)
        self.audit_vault = InciAuditVaultService(db=self.db)

    def process_query(
        self,
        raw_query: str,
        formulator_id: str = "formulator_alpha",
        product_type: str | None = None,
        query_id: str = "Q-CLI",
        force_edition_id: str | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Execute full 7-module INCI rewrite, guard evaluation, and WAL audit persistence."""
        parsed = self.span_parser.parse_query(raw_query, query_id=query_id, product_type=product_type)
        mappings = self.alias_solver.resolve_parse_result(parsed)
        decision = self.canary_ctrl.route_edition(
            formulator_id=formulator_id,
            force_edition_id=force_edition_id,
        )
        snapshot = self.vocab_store.load_snapshot(decision.selected_edition_id)
        ticket = self.dose_guard.evaluate_mappings(
            mappings=mappings,
            snapshot=snapshot,
            product_type=parsed.product_type,
            ticket_id=f"TKT-{query_id}",
        )
        rewrite_graph = self.query_ranker.rank_rewrites(
            parse_result=parsed,
            mappings=mappings,
            ticket=ticket,
            use_cache=use_cache,
        )
        receipt = self.audit_vault.record_receipt(
            receipt_id=f"RCPT-{query_id}-{decision.selected_edition_id}",
            parse_result=parsed,
            mappings=mappings,
            decision=decision,
            ticket=ticket,
            rewrite_graph=rewrite_graph,
        )
        return {
            "receipt": asdict(receipt),
            "ticket": asdict(ticket),
            "rewrite_graph": asdict(rewrite_graph),
        }


def run_demo_command(db_path: Path, policy_path: Path | None) -> dict[str, Any]:
    """Run end-to-end sample cosmetic queries across stable and canary lexicon editions."""
    ctx = CosmeticPipelineContext(db_path=db_path, policy_path=policy_path)
    queries_doc = _load_json(ctx.data_dir / "cosmetic_queries.json")
    results = []
    for q in queries_doc["queries"]:
        res = ctx.process_query(
            raw_query=q["raw_query"],
            formulator_id=q["formulator_id"],
            product_type=q["product_type"],
            query_id=q["query_id"],
        )
        results.append(res["receipt"])
    # Demonstrate canary cutover on same query invalidating rewrite cache
    canary_res = ctx.process_query(
        raw_query="维A醇 0.4% 面霜",
        formulator_id="formulator_alpha",
        product_type="leave_on",
        query_id="Q-CANARY-COMPARE",
        force_edition_id="lex-2026.12-canary",
    )
    stable_res = ctx.process_query(
        raw_query="维A醇 0.4% 面霜",
        formulator_id="formulator_alpha",
        product_type="leave_on",
        query_id="Q-STABLE-COMPARE",
        force_edition_id="lex-2026.11-stable",
    )
    reconcile = ctx.audit_vault.reconcile_edition()
    return {
        "mode": "demo",
        "journal_mode": ctx.db.journal_mode(),
        "sample_receipts": results,
        "canary_vs_stable": {
            "stable_verdict": stable_res["receipt"]["verdict"],
            "canary_verdict": canary_res["receipt"]["verdict"],
            "stable_digest": stable_res["receipt"]["edition_digest"],
            "canary_digest": canary_res["receipt"]["edition_digest"],
        },
        "reconcile": asdict(reconcile),
    }


def run_degraded_command(db_path: Path, policy_path: Path | None) -> dict[str, Any]:
    """Execute dirty/degraded test fixtures covering all domain traps."""
    ctx = CosmeticPipelineContext(db_path=db_path, policy_path=policy_path)
    deg_doc = _load_json(ctx.data_dir / "degraded_queries.json")
    outcomes: list[dict[str, Any]] = []

    for case in deg_doc["degraded_cases"]:
        cid = case["case_id"]
        if cid == "DEG-EXTREME-LOGITS":
            norm = ctx.query_ranker.normalize_logits(case["logits"])
            outcomes.append({"case_id": cid, "trap": case["trap"], "result": norm})
            continue
        if cid == "DEG-EMPTY-POSITIVES":
            eval_cases = [
                QueryEvalCase(
                    query_id=item["query_id"],
                    predicted=tuple(item["predicted"]),
                    positives=tuple(item["positives"]),
                )
                for item in case["eval_queries"]
            ]
            report = ctx.query_ranker.evaluate_benchmark(eval_cases, k=5)
            outcomes.append({"case_id": cid, "trap": case["trap"], "result": asdict(report)})
            continue

        if "extra_edges" in case:
            extra = [AliasEdge(**e) for e in case["extra_edges"]]
            ctx.alias_solver.ingest_edges(extra)

        res = ctx.process_query(
            raw_query=case["raw_query"],
            formulator_id="degraded_tester",
            product_type=case.get("product_type"),
            query_id=cid,
        )
        outcomes.append(
            {
                "case_id": cid,
                "trap": case["trap"],
                "verdict": res["receipt"]["verdict"],
                "diagnostics": res["receipt"]["diagnostics"],
                "blocked": res["receipt"]["blocked_ingredients"],
                "top_rewrite": res["receipt"]["top_rewrite_tokens"],
            }
        )

    # Also verify stale optimistic lock rejection
    stale_status = "UNTRIGGERED"
    try:
        ctx.canary_ctrl.activate_canary("lex-2026.12-canary", expected_version=999)
    except StaleEditionError as exc:
        stale_status = f"{exc.code}:expected={exc.expected_version}:actual={exc.actual_version}"

    return {
        "mode": "degraded",
        "cases": outcomes,
        "optimistic_lock_guard": stale_status,
    }


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser for cosmetic_inci_query."""
    parser = argparse.ArgumentParser(prog="cosmetic_inci_query", description="Cosmetic INCI query rewrite CLI")
    parser.add_argument("--db-path", default=str(_default_db_path()), help="SQLite WAL path")
    parser.add_argument("--policy", default=None, help="Policy JSON path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run sample cosmetic INCI pipeline demo")
    sub.add_parser("degraded", help="Run degraded and dirty-input trap verification")

    rw = sub.add_parser("rewrite", help="Rewrite and guard a single cosmetic query")
    rw.add_argument("--query", required=True, help="Raw cosmetic ingredient query")
    rw.add_argument("--formulator", default="formulator_alpha", help="Formulator identifier")
    rw.add_argument("--product-type", choices=["leave_on", "rinse_off"], default=None)
    rw.add_argument("--edition", default=None, help="Optional forced lexicon edition_id")

    cn = sub.add_parser("canary", help="Manage canary lexicon editions")
    cn.add_argument(
        "--action",
        choices=["status", "inspect", "activate", "promote", "rollback"],
        default="status",
    )
    cn.add_argument("--edition-id", default="lex-2026.12-canary")
    cn.add_argument("--expected-version", type=int, default=1)
    cn.add_argument("--bps", type=int, default=3000)

    au = sub.add_parser("audit", help="Reconcile persisted audit receipts")
    au.add_argument("--edition-id", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning structured JSON on stdout."""
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db_path)
    policy_path = Path(args.policy) if args.policy else None

    try:
        if args.command == "demo":
            payload = run_demo_command(db_path, policy_path)
        elif args.command == "degraded":
            payload = run_degraded_command(db_path, policy_path)
        elif args.command == "rewrite":
            ctx = CosmeticPipelineContext(db_path=db_path, policy_path=policy_path)
            payload = ctx.process_query(
                raw_query=args.query,
                formulator_id=args.formulator,
                product_type=args.product_type,
                force_edition_id=args.edition,
            )
        elif args.command == "canary":
            ctx = CosmeticPipelineContext(db_path=db_path, policy_path=policy_path)
            if args.action == "status":
                payload = {"editions": [asdict(e) for e in ctx.canary_ctrl.list_editions()]}
            elif args.action == "inspect":
                conflicts = ctx.canary_ctrl.inspect_rule_conflicts(args.edition_id)
                payload = {
                    "edition_id": args.edition_id,
                    "release_blocked": any(c.blocks_release for c in conflicts),
                    "conflicts": [asdict(c) for c in conflicts],
                }
            elif args.action == "activate":
                ed = ctx.canary_ctrl.activate_canary(args.edition_id, args.expected_version, args.bps)
                payload = {"activated": asdict(ed)}
            elif args.action == "promote":
                ed = ctx.canary_ctrl.promote_to_active(args.edition_id, args.expected_version)
                payload = {"promoted": asdict(ed)}
            else:
                ed = ctx.canary_ctrl.rollback_canary(args.edition_id, args.expected_version)
                payload = {"rolled_back": asdict(ed)}
        elif args.command == "audit":
            ctx = CosmeticPipelineContext(db_path=db_path, policy_path=policy_path)
            payload = {"reconcile": asdict(ctx.audit_vault.reconcile_edition(args.edition_id))}
        else:
            payload = {"error": "UNKNOWN_COMMAND"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except (CosmeticDomainError, StaleEditionError, ReleaseGateError, ValueError, KeyError) as exc:
        print(json.dumps({"error": str(exc), "code": getattr(exc, "code", "DOMAIN_ERROR")}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
