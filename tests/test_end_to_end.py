"""End-to-end integration tests for CLI, HTTP prefix-table server, and WAL propagation."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from cosmetic_inci_query.cli import CosmeticPipelineContext, main as cli_main
from cosmetic_inci_query.server import create_server, dispatch_prefix_route


class TestEndToEndCosmeticInci(unittest.TestCase):
    """End-to-end tests covering 7-module WAL propagation, CLI, and ThreadingHTTPServer."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "e2e.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_canary_cutover_propagates_across_wal_store_guard_ranker_vault(self) -> None:
        """Canary edition cutover invalidates cache and tightens Retinol 0.4% verdict to DOSAGE_EXCEEDED."""
        ctx = CosmeticPipelineContext(db_path=self.db_path)
        stable = ctx.process_query(
            raw_query="维A醇 0.4% 面霜",
            formulator_id="formulator_alpha",
            product_type="leave_on",
            query_id="Q-PROP-1",
            force_edition_id="lex-2026.11-stable",
        )
        self.assertEqual(stable["receipt"]["verdict"], "PASS")
        self.assertFalse(stable["rewrite_graph"]["cache_hit"])

        # Same edition hits cache
        stable_cached = ctx.process_query(
            raw_query="维A醇 0.4% 面霜",
            formulator_id="formulator_alpha",
            product_type="leave_on",
            query_id="Q-PROP-2",
            force_edition_id="lex-2026.11-stable",
        )
        self.assertTrue(stable_cached["rewrite_graph"]["cache_hit"])

        # Promote canary edition to ACTIVE -> new edition_digest invalidates cache and triggers stricter guard
        ctx.canary_ctrl.promote_to_active("lex-2026.12-canary", expected_version=1)
        canary = ctx.process_query(
            raw_query="维A醇 0.4% 面霜",
            formulator_id="formulator_alpha",
            product_type="leave_on",
            query_id="Q-PROP-3",
        )
        self.assertEqual(canary["receipt"]["edition_id"], "lex-2026.12-canary")
        self.assertEqual(canary["receipt"]["verdict"], "DOSAGE_EXCEEDED")
        self.assertFalse(canary["rewrite_graph"]["cache_hit"])

        summary = ctx.audit_vault.reconcile_edition()
        self.assertTrue(summary.integrity_ok)
        self.assertEqual(summary.total_receipts, 3)

    def test_cli_demo_outputs_valid_json_and_wal_mode(self) -> None:
        """CLI demo command runs full sample_data workflow and emits structured JSON."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db-path", str(self.db_path), "demo"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertEqual(payload["journal_mode"], "wal")
        self.assertTrue(payload["reconcile"]["integrity_ok"])
        self.assertEqual(payload["canary_vs_stable"]["stable_verdict"], "PASS")
        self.assertEqual(payload["canary_vs_stable"]["canary_verdict"], "DOSAGE_EXCEEDED")

    def test_cli_degraded_exercises_all_dirty_traps(self) -> None:
        """CLI degraded command exercises , , , , , ."""
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["--db-path", str(self.db_path), "degraded"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        self.assertIn("STALE_EDITION_CONFLICT", payload["optimistic_lock_guard"])
        self.assertEqual(len(payload["cases"]), 5)

    def test_cli_rewrite_and_audit_subcommands(self) -> None:
        """CLI rewrite and audit subcommands execute and return structured JSON."""
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli_main(["--db-path", str(self.db_path), "rewrite", "--query", "对苯二酚 1% 精华"])
        self.assertEqual(rc1, 0)
        rw_payload = json.loads(buf1.getvalue())
        self.assertEqual(rw_payload["receipt"]["verdict"], "BLOCKED")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(["--db-path", str(self.db_path), "audit"])
        self.assertEqual(rc2, 0)
        au_payload = json.loads(buf2.getvalue())
        self.assertEqual(au_payload["reconcile"]["blocked_count"], 1)

    def test_prefix_dispatcher_routes_and_conflict_status(self) -> None:
        """Pure prefix-table dispatcher handles all routes and maps stale version to 409 CONFLICT."""
        ctx = CosmeticPipelineContext(db_path=self.db_path)
        code, health = dispatch_prefix_route(ctx, "GET", "/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(health["journal_mode"], "wal")

        code_r, routes = dispatch_prefix_route(ctx, "GET", "/routes")
        self.assertEqual(code_r, 200)
        self.assertGreaterEqual(len(routes["routes"]), 8)

        code_c, conflict = dispatch_prefix_route(
            ctx,
            "POST",
            "/api/canary/switch",
            {"action": "promote", "edition_id": "lex-2026.12-canary", "expected_version": 99},
        )
        self.assertEqual(code_c, 409)
        self.assertEqual(conflict["code"], "STALE_EDITION_CONFLICT")

    def test_release_gate_blocks_contradictory_edition_over_http(self) -> None:
        """An edition whose rules lower a prohibition without exemption is refused with 409."""
        ctx = CosmeticPipelineContext(db_path=self.db_path)
        # The seeded conflicted draft carries a BLOCKER (global ban vs non-exempt restriction).
        code, body = dispatch_prefix_route(
            ctx,
            "POST",
            "/api/canary/switch",
            {"action": "activate", "edition_id": "lex-2027.01-conflicted", "expected_version": 1},
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["code"], "RULE_CONFLICT_RELEASE_BLOCKED")
        # No partial cutover: the edition remains a DRAFT.
        editions = {e.edition_id: e.status for e in ctx.canary_ctrl.list_editions()}
        self.assertEqual(editions["lex-2027.01-conflicted"], "DRAFT")

    def test_live_threading_http_server_ephemeral_port(self) -> None:
        """Live ThreadingHTTPServer bound to ('127.0.0.1', 0) serves /healthz and /api/rank/rewrite."""
        srv = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/rank/rewrite",
                data=json.dumps({"raw_query": "VB3 5% 精华", "query_id": "Q-LIVE"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["receipt"]["top_rewrite_tokens"], ["NIACINAMIDE"])
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
