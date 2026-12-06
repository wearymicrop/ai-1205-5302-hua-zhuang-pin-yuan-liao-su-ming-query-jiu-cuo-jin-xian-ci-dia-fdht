"""Standard library ThreadingHTTPServer with prefix-table route dispatcher."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from cosmetic_inci_query.cli import CosmeticPipelineContext
from cosmetic_inci_query.canary_lexicon_ctrl import ReleaseGateError, StaleEditionError
from cosmetic_inci_query.core import CosmeticDomainError
from cosmetic_inci_query.inci_span_parser import SpanParseError
from cosmetic_inci_query.restricted_dose_guard import DoseCheckItem

RouteHandler = Callable[[CosmeticPipelineContext, dict[str, Any], dict[str, list[str]]], tuple[int, dict[str, Any]]]


def _handle_healthz(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {
        "status": "ok",
        "service": "cosmetic_inci_query",
        "journal_mode": ctx.db.journal_mode(),
        "editions": len(ctx.canary_ctrl.list_editions()),
    }


def _handle_routes(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    return HTTPStatus.OK, {
        "routes": [
            {"method": method, "prefix": prefix}
            for method, prefix in sorted(PREFIX_ROUTES.keys())
        ]
    }


def _handle_span_parse(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    raw_query = str(body.get("raw_query", ""))
    parsed = ctx.span_parser.parse_query(
        raw_query=raw_query,
        query_id=str(body.get("query_id", "Q-HTTP")),
        product_type=body.get("product_type"),
    )
    return HTTPStatus.OK, asdict(parsed)


def _handle_alias_resolve(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    terms = list(body.get("terms", []))
    resolved = [asdict(ctx.alias_solver.resolve_term(str(t), span_id=f"SP-{i + 1:02d}")) for i, t in enumerate(terms)]
    return HTTPStatus.OK, {"resolved": resolved}


def _handle_canary_switch(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    action = str(body.get("action", "activate"))
    edition_id = str(body.get("edition_id", ""))
    expected_version = int(body.get("expected_version", 0))
    if action == "activate":
        ed = ctx.canary_ctrl.activate_canary(edition_id, expected_version, body.get("canary_bps"))
    elif action == "promote":
        ed = ctx.canary_ctrl.promote_to_active(edition_id, expected_version)
    elif action == "rollback":
        ed = ctx.canary_ctrl.rollback_canary(edition_id, expected_version)
    else:
        return HTTPStatus.BAD_REQUEST, {"code": "INVALID_ACTION", "error": f"Unsupported action: {action}"}
    return HTTPStatus.OK, {"edition": asdict(ed)}


def _handle_banlist_snapshot(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    ed_list = query.get("edition_id")
    if ed_list:
        snap = ctx.vocab_store.load_snapshot(ed_list[0])
    else:
        formulator_id = query.get("formulator_id", ["formulator_alpha"])[0]
        snap = ctx.vocab_store.load_routed_snapshot(formulator_id)
    return HTTPStatus.OK, {
        "edition_id": snap.edition_id,
        "version": snap.version,
        "status": snap.status,
        "snapshot_digest": snap.snapshot_digest,
        "has_blocking_conflict": snap.has_blocking_conflict,
        "conflicts": [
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
            for c in snap.conflicts
        ],
        "rules": [
            {
                "rule_id": r.rule_id,
                "inci_name": r.inci_name,
                "cas": r.cas,
                "tier": r.tier.value,
                "product_scope": r.product_scope,
                "max_percent": r.max_percent,
                "exemption_scope": r.exemption_scope,
            }
            for r in snap.rules
        ],
    }


def _handle_guard_check(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    edition_id = str(body.get("edition_id", "lex-2026.11-stable"))
    product_type = str(body.get("product_type", "leave_on"))
    snap = ctx.vocab_store.load_snapshot(edition_id)
    items = [
        DoseCheckItem(
            span_id=str(it.get("span_id", f"SP-{i + 1:02d}")),
            canonical_inci=str(it["canonical_inci"]).upper(),
            primary_cas=str(it.get("primary_cas", "")),
            percent_ww=float(it["percent_ww"]) if it.get("percent_ww") is not None else None,
        )
        for i, it in enumerate(body.get("items", []))
    ]
    ticket = ctx.dose_guard.evaluate_items(items=items, snapshot=snap, product_type=product_type)
    return HTTPStatus.OK, asdict(ticket)


def _handle_rank_rewrite(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    res = ctx.process_query(
        raw_query=str(body.get("raw_query", "")),
        formulator_id=str(body.get("formulator_id", "formulator_alpha")),
        product_type=body.get("product_type"),
        query_id=str(body.get("query_id", "Q-HTTP")),
        force_edition_id=body.get("force_edition_id"),
        use_cache=bool(body.get("use_cache", True)),
    )
    return HTTPStatus.OK, res


def _handle_audit_reconcile(
    ctx: CosmeticPipelineContext, body: dict[str, Any], query: dict[str, list[str]]
) -> tuple[int, dict[str, Any]]:
    ed_id = query.get("edition_id", [None])[0]
    summary = ctx.audit_vault.reconcile_edition(edition_id=ed_id)
    return HTTPStatus.OK, asdict(summary)


# Prefix-table HTTP route registry
PREFIX_ROUTES: dict[tuple[str, str], RouteHandler] = {
    ("GET", "/healthz"): _handle_healthz,
    ("GET", "/routes"): _handle_routes,
    ("POST", "/api/span/parse"): _handle_span_parse,
    ("POST", "/api/alias/resolve"): _handle_alias_resolve,
    ("POST", "/api/canary/switch"): _handle_canary_switch,
    ("GET", "/api/banlist/snapshot"): _handle_banlist_snapshot,
    ("POST", "/api/guard/check"): _handle_guard_check,
    ("POST", "/api/rank/rewrite"): _handle_rank_rewrite,
    ("GET", "/api/audit/reconcile"): _handle_audit_reconcile,
}


def dispatch_prefix_route(
    ctx: CosmeticPipelineContext,
    method: str,
    raw_path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure prefix-table dispatcher usable in tests without opening network sockets."""
    parsed_url = urlparse(raw_path)
    clean_path = parsed_url.path.rstrip("/") or "/"
    query = parse_qs(parsed_url.query)
    body = payload or {}

    handler = PREFIX_ROUTES.get((method.upper(), clean_path))
    if handler is None:
        # Prefix fallback match for nested sub-resources
        for (m, prefix), fn in sorted(PREFIX_ROUTES.items(), key=lambda kv: len(kv[0][1]), reverse=True):
            if m == method.upper() and prefix != "/" and clean_path.startswith(prefix + "/"):
                handler = fn
                break

    if handler is None:
        return HTTPStatus.NOT_FOUND, {"code": "ROUTE_NOT_FOUND", "error": f"{method} {clean_path} not found"}

    try:
        return handler(ctx, body, query)
    except (StaleEditionError, ReleaseGateError) as exc:
        return HTTPStatus.CONFLICT, {"code": exc.code, "error": str(exc)}
    except (CosmeticDomainError, SpanParseError) as exc:
        return HTTPStatus.BAD_REQUEST, {"code": exc.code, "error": str(exc)}
    except (KeyError, ValueError, TypeError) as exc:
        return HTTPStatus.BAD_REQUEST, {"code": "INVALID_INPUT", "error": str(exc)}


def create_server(
    host: str = "127.0.0.1",
    port: int = 18402,
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer bound to an isolated CosmeticPipelineContext."""
    actual_db = Path(db_path) if db_path else Path(tempfile.gettempdir()) / "cosmetic_inci_http.db"
    ctx = CosmeticPipelineContext(db_path=actual_db, policy_path=policy_path)

    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            code, resp = dispatch_prefix_route(ctx, "GET", self.path)
            self._send_json(code, resp)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except json.JSONDecodeError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"code": "INVALID_JSON", "error": str(exc)})
                return
            code, resp = dispatch_prefix_route(ctx, "POST", self.path, body)
            self._send_json(code, resp)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    return ThreadingHTTPServer((host, port), _Handler)


def main(argv: list[str] | None = None) -> int:
    """Start the HTTP server process."""
    parser = argparse.ArgumentParser(description="cosmetic_inci_query HTTP server")
    parser.add_argument("--host", default=os.environ.get("COSMETIC_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("COSMETIC_PORT", "18402")))
    parser.add_argument("--db-path", default=os.environ.get("COSMETIC_DB_PATH"))
    parser.add_argument("--policy", default=os.environ.get("COSMETIC_POLICY_PATH"))
    args = parser.parse_args(argv)

    srv = create_server(host=args.host, port=args.port, db_path=args.db_path, policy_path=args.policy)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
