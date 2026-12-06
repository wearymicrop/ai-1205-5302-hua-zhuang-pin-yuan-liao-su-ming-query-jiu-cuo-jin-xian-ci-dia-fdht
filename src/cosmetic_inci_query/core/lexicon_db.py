"""SQLite WAL manager for versioned cosmetic banlist editions, cache state, and audit receipts."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class CosmeticDomainError(Exception):
    """Base domain exception carrying a structured reason code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class OptimisticLockConflict(CosmeticDomainError):
    """Raised when an edition update or switch carries a stale expected_version."""

    def __init__(self, edition_id: str, expected_version: int, actual_version: int) -> None:
        super().__init__(
            "STALE_EDITION_CONFLICT",
            f"Edition '{edition_id}' version mismatch: expected={expected_version}, actual={actual_version}",
        )
        self.edition_id = edition_id
        self.expected_version = expected_version
        self.actual_version = actual_version


class PolicyConfigError(CosmeticDomainError):
    """Raised when policy configuration cannot be read or validated."""


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_payload_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_policy_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load cosmetic policy configuration JSON from disk or default location."""
    if path is None:
        candidate = Path(__file__).resolve().parents[3] / "configs" / "cosmetic_policy.json"
    else:
        candidate = Path(path)
    if not candidate.is_file():
        raise PolicyConfigError("POLICY_NOT_FOUND", f"Policy file missing: {candidate}")
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PolicyConfigError("POLICY_INVALID_JSON", f"Failed to parse policy JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyConfigError("POLICY_INVALID_SHAPE", "Policy JSON root must be an object")
    return data


class LexiconWALDatabase:
    """SQLite WAL storage engine coordinating lexicon editions, rules, cache, and receipts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Open a WAL-enabled SQLite connection with immediate transaction cleanup."""
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lexicon_editions (
                    edition_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    canary_bps INTEGER NOT NULL DEFAULT 0,
                    snapshot_digest TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS banlist_rules (
                    edition_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    inci_name TEXT NOT NULL,
                    cas TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    product_scope TEXT NOT NULL,
                    max_percent REAL NOT NULL,
                    synergy_group TEXT NOT NULL DEFAULT '',
                    regulatory_priority INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    exemption_scope TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (edition_id, rule_id),
                    FOREIGN KEY (edition_id) REFERENCES lexicon_editions(edition_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS rewrite_cache (
                    cache_key TEXT PRIMARY KEY,
                    edition_id TEXT NOT NULL,
                    edition_digest TEXT NOT NULL,
                    policy_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_receipts (
                    receipt_id TEXT PRIMARY KEY,
                    query_id TEXT NOT NULL,
                    formulator_id TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    edition_digest TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    cache_hit INTEGER NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS edition_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    edition_id TEXT NOT NULL,
                    from_status TEXT NOT NULL,
                    to_status TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    canary_bps INTEGER NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            # Idempotent migration for databases created before exemption support.
            existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(banlist_rules);").fetchall()}
            if "exemption_scope" not in existing_cols:
                conn.execute(
                    "ALTER TABLE banlist_rules ADD COLUMN exemption_scope TEXT NOT NULL DEFAULT '';"
                )

    def journal_mode(self) -> str:
        """Inspect active SQLite journal mode."""
        with self.connection() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def upsert_edition(
        self,
        edition_id: str,
        status: str,
        canary_bps: int,
        rules: list[dict[str, Any]],
        description: str = "",
        expected_version: int | None = None,
        actor: str = "system",
    ) -> dict[str, Any]:
        """Insert or update a lexicon edition and its rules under optimistic version control."""
        canonical_rules = [
            {
                "rule_id": str(r["rule_id"]),
                "inci_name": str(r["inci_name"]).strip().upper(),
                "cas": str(r.get("cas", "")).strip(),
                "tier": str(r["tier"]).upper(),
                "product_scope": str(r.get("product_scope", "ALL")),
                "max_percent": float(r.get("max_percent", 0.0)),
                "synergy_group": str(r.get("synergy_group", "")).strip().upper(),
                "regulatory_priority": int(r.get("regulatory_priority", 100)),
                "reason": str(r.get("reason", "")),
                "exemption_scope": str(r.get("exemption_scope", "")).strip(),
            }
            for r in sorted(rules, key=lambda item: str(item.get("rule_id", "")))
        ]
        digest = compute_payload_sha256(canonical_rules)
        now = utc_now_iso()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT version, status FROM lexicon_editions WHERE edition_id = ?;",
                    (edition_id,),
                ).fetchone()
                if row is None:
                    if expected_version not in (None, 0):
                        raise OptimisticLockConflict(edition_id, int(expected_version), 0)
                    new_version = 1
                    from_status = "NONE"
                    conn.execute(
                        """
                        INSERT INTO lexicon_editions
                        (edition_id, version, status, canary_bps, snapshot_digest, description, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?);
                        """,
                        (edition_id, new_version, status, canary_bps, digest, description, now),
                    )
                else:
                    actual_version = int(row["version"])
                    from_status = str(row["status"])
                    if expected_version is not None and expected_version != actual_version:
                        raise OptimisticLockConflict(edition_id, int(expected_version), actual_version)
                    new_version = actual_version + 1
                    conn.execute(
                        """
                        UPDATE lexicon_editions
                        SET version = ?, status = ?, canary_bps = ?, snapshot_digest = ?, description = ?, updated_at = ?
                        WHERE edition_id = ?;
                        """,
                        (new_version, status, canary_bps, digest, description, now, edition_id),
                    )
                    conn.execute("DELETE FROM banlist_rules WHERE edition_id = ?;", (edition_id,))

                for rule in rules:
                    conn.execute(
                        """
                        INSERT INTO banlist_rules
                        (edition_id, rule_id, inci_name, cas, tier, product_scope,
                         max_percent, synergy_group, regulatory_priority, reason, exemption_scope)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            edition_id,
                            str(rule["rule_id"]),
                            str(rule["inci_name"]).upper(),
                            str(rule.get("cas", "")),
                            str(rule["tier"]),
                            str(rule.get("product_scope", "ALL")),
                            float(rule.get("max_percent", 0.0)),
                            str(rule.get("synergy_group", "")),
                            int(rule.get("regulatory_priority", 100)),
                            str(rule.get("reason", "")),
                            str(rule.get("exemption_scope", "")),
                        ),
                    )
                conn.execute(
                    """
                    INSERT INTO edition_events
                    (edition_id, from_status, to_status, version, canary_bps, actor, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (edition_id, from_status, status, new_version, canary_bps, actor, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return {
            "edition_id": edition_id,
            "version": new_version,
            "status": status,
            "canary_bps": canary_bps,
            "snapshot_digest": digest,
            "rule_count": len(rules),
            "updated_at": now,
        }

    def update_edition_state(
        self,
        edition_id: str,
        new_status: str,
        canary_bps: int,
        expected_version: int,
        actor: str = "operator",
        demote_other_active: bool = False,
    ) -> dict[str, Any]:
        """Atomically transition an edition status with strict expected_version CAS."""
        now = utc_now_iso()
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT version, status, snapshot_digest FROM lexicon_editions WHERE edition_id = ?;",
                    (edition_id,),
                ).fetchone()
                if row is None:
                    raise CosmeticDomainError("EDITION_NOT_FOUND", f"Edition '{edition_id}' does not exist")
                actual_version = int(row["version"])
                if expected_version != actual_version:
                    raise OptimisticLockConflict(edition_id, expected_version, actual_version)
                if demote_other_active and new_status == "ACTIVE":
                    conn.execute(
                        """
                        UPDATE lexicon_editions
                        SET status = 'RETIRED', canary_bps = 0, version = version + 1, updated_at = ?
                        WHERE status = 'ACTIVE' AND edition_id != ?;
                        """,
                        (now, edition_id),
                    )
                new_version = actual_version + 1
                conn.execute(
                    """
                    UPDATE lexicon_editions
                    SET status = ?, canary_bps = ?, version = ?, updated_at = ?
                    WHERE edition_id = ?;
                    """,
                    (new_status, canary_bps, new_version, now, edition_id),
                )
                conn.execute(
                    """
                    INSERT INTO edition_events
                    (edition_id, from_status, to_status, version, canary_bps, actor, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?);
                    """,
                    (edition_id, str(row["status"]), new_status, new_version, canary_bps, actor, now),
                )
                conn.execute("COMMIT;")
                return {
                    "edition_id": edition_id,
                    "version": new_version,
                    "status": new_status,
                    "canary_bps": canary_bps,
                    "snapshot_digest": str(row["snapshot_digest"]),
                    "updated_at": now,
                }
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_edition(self, edition_id: str) -> dict[str, Any] | None:
        """Fetch one lexicon edition metadata record."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM lexicon_editions WHERE edition_id = ?;",
                (edition_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_editions(self) -> list[dict[str, Any]]:
        """List all persisted lexicon editions ordered by edition_id."""
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM lexicon_editions ORDER BY edition_id ASC;").fetchall()
            return [dict(r) for r in rows]

    def load_rules_for_edition(self, edition_id: str) -> list[dict[str, Any]]:
        """Load all banlist rules associated with edition_id."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM banlist_rules WHERE edition_id = ? ORDER BY rule_id ASC;",
                (edition_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def put_cached_rewrite(
        self,
        cache_key: str,
        edition_id: str,
        edition_digest: str,
        policy_hash: str,
        payload: dict[str, Any],
    ) -> None:
        """Persist a computed rewrite graph keyed by digest and policy hash."""
        now = utc_now_iso()
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO rewrite_cache
                    (cache_key, edition_id, edition_digest, policy_hash, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (cache_key, edition_id, edition_digest, policy_hash, encoded, now),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_cached_rewrite(self, cache_key: str) -> dict[str, Any] | None:
        """Retrieve cached rewrite payload by exact key."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM rewrite_cache WHERE cache_key = ?;",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            return {
                "cache_key": str(row["cache_key"]),
                "edition_id": str(row["edition_id"]),
                "edition_digest": str(row["edition_digest"]),
                "policy_hash": str(row["policy_hash"]),
                "payload": json.loads(str(row["payload_json"])),
                "created_at": str(row["created_at"]),
            }

    def save_audit_receipt(self, receipt: dict[str, Any]) -> str:
        """Persist an audit receipt and return its SHA-256 payload digest."""
        now = utc_now_iso()
        digest = compute_payload_sha256(receipt)
        encoded = json.dumps(receipt, ensure_ascii=False, sort_keys=True)
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO audit_receipts
                    (receipt_id, query_id, formulator_id, edition_id, edition_digest,
                     verdict, cache_hit, payload_sha256, receipt_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        str(receipt["receipt_id"]),
                        str(receipt["query_id"]),
                        str(receipt["formulator_id"]),
                        str(receipt["edition_id"]),
                        str(receipt["edition_digest"]),
                        str(receipt["verdict"]),
                        1 if receipt.get("cache_hit") else 0,
                        digest,
                        encoded,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return digest

    def list_audit_receipts(self, edition_id: str | None = None) -> list[dict[str, Any]]:
        """List stored audit receipts optionally filtered by edition_id."""
        with self.connection() as conn:
            if edition_id:
                rows = conn.execute(
                    "SELECT * FROM audit_receipts WHERE edition_id = ? ORDER BY created_at ASC, receipt_id ASC;",
                    (edition_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_receipts ORDER BY created_at ASC, receipt_id ASC;"
                ).fetchall()
            return [dict(r) for r in rows]
