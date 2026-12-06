"""Service facade for versioned cosmetic banlist vocabulary snapshots."""

from __future__ import annotations

from typing import Any

from cosmetic_inci_query.banlist_vocab_store.contracts import (
    BanlistSnapshot,
    EditionDiffSummary,
    IngredientRule,
)
from cosmetic_inci_query.banlist_vocab_store.vocab_snapshot import (
    diff_snapshots,
    index_snapshot,
)
from cosmetic_inci_query.canary_lexicon_ctrl.service import CanaryLexiconCtrlService
from cosmetic_inci_query.core.lexicon_db import CosmeticDomainError, LexiconWALDatabase


class BanlistVocabStoreService:
    """Load, verify, and query versioned banlist snapshots synchronized with canary control."""

    def __init__(
        self,
        db: LexiconWALDatabase,
        canary_ctrl: CanaryLexiconCtrlService | None = None,
    ) -> None:
        self.db = db
        self.canary_ctrl = canary_ctrl

    def load_snapshot(self, edition_id: str, verify_digest: bool = True) -> BanlistSnapshot:
        """Load and index a specific lexicon edition snapshot from WAL database."""
        meta = self.db.get_edition(edition_id)
        if meta is None:
            raise CosmeticDomainError("EDITION_NOT_FOUND", f"Lexicon edition '{edition_id}' not found")
        raw_rules = self.db.load_rules_for_edition(edition_id)
        return index_snapshot(meta, raw_rules, verify_digest=verify_digest)

    def load_routed_snapshot(
        self,
        formulator_id: str,
        channel: str = "default",
        force_edition_id: str | None = None,
    ) -> BanlistSnapshot:
        """Resolve edition via CanaryLexiconCtrlService and load its verified rule snapshot."""
        if self.canary_ctrl is None:
            raise CosmeticDomainError("CANARY_CTRL_UNBOUND", "CanaryLexiconCtrlService is not bound")
        decision = self.canary_ctrl.route_edition(
            formulator_id=formulator_id,
            channel=channel,
            force_edition_id=force_edition_id,
        )
        return self.load_snapshot(decision.selected_edition_id, verify_digest=True)

    def lookup_rules(
        self,
        snapshot: BanlistSnapshot,
        inci_name: str,
        cas: str = "",
    ) -> list[IngredientRule]:
        """Find all candidate rules matching INCI name or CAS number without duplicates."""
        seen: dict[str, IngredientRule] = {}
        for rule in snapshot.by_inci.get(inci_name.strip().upper(), ()):
            seen[rule.rule_id] = rule
        if cas.strip():
            for rule in snapshot.by_cas.get(cas.strip(), ()):
                seen[rule.rule_id] = rule
        return [seen[k] for k in sorted(seen)]

    def compare_editions(self, base_edition_id: str, target_edition_id: str) -> EditionDiffSummary:
        """Diff rules between two stored lexicon editions."""
        base_snap = self.load_snapshot(base_edition_id)
        target_snap = self.load_snapshot(target_edition_id)
        return diff_snapshots(base_snap, target_snap)

    def seed_editions_from_dicts(self, editions: list[dict[str, Any]]) -> list[BanlistSnapshot]:
        """Bulk-load initial lexicon editions into WAL store and return verified snapshots."""
        snapshots: list[BanlistSnapshot] = []
        for item in editions:
            self.db.upsert_edition(
                edition_id=str(item["edition_id"]),
                status=str(item.get("status", "DRAFT")),
                canary_bps=int(item.get("canary_bps", 0)),
                rules=list(item.get("rules", [])),
                description=str(item.get("description", "")),
                actor="seed",
            )
            snapshots.append(self.load_snapshot(str(item["edition_id"])))
        return snapshots
