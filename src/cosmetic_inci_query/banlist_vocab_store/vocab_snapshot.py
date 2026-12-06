"""Snapshot indexing, SHA-256 integrity verification, and edition delta diffing."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from cosmetic_inci_query.banlist_vocab_store.contracts import (
    BanTier,
    BanlistSnapshot,
    EditionDiffSummary,
    IngredientRule,
)
from cosmetic_inci_query.core.lexicon_db import CosmeticDomainError, compute_payload_sha256


def build_rule_object(raw: dict[str, Any]) -> IngredientRule:
    """Construct a validated IngredientRule dataclass from a database/JSON row."""
    return IngredientRule(
        rule_id=str(raw["rule_id"]),
        inci_name=str(raw["inci_name"]).strip().upper(),
        cas=str(raw.get("cas", "")).strip(),
        tier=BanTier(str(raw["tier"]).upper()),
        product_scope=str(raw.get("product_scope", "ALL")),
        max_percent=float(raw.get("max_percent", 0.0)),
        synergy_group=str(raw.get("synergy_group", "")).strip().upper(),
        regulatory_priority=int(raw.get("regulatory_priority", 100)),
        reason=str(raw.get("reason", "")),
    )


def compute_rules_digest(rules: list[IngredientRule]) -> str:
    """Compute canonical SHA-256 digest matching LexiconWALDatabase rule serialization."""
    payload = [
        {
            "rule_id": r.rule_id,
            "inci_name": r.inci_name,
            "cas": r.cas,
            "tier": r.tier.value,
            "product_scope": r.product_scope,
            "max_percent": r.max_percent,
            "synergy_group": r.synergy_group,
            "regulatory_priority": r.regulatory_priority,
            "reason": r.reason,
        }
        for r in sorted(rules, key=lambda item: item.rule_id)
    ]
    return compute_payload_sha256(payload)


def index_snapshot(
    edition_meta: dict[str, Any],
    raw_rules: list[dict[str, Any]],
    verify_digest: bool = True,
) -> BanlistSnapshot:
    """Index rules by INCI name and CAS number and verify edition snapshot digest."""
    rules = [build_rule_object(r) for r in raw_rules]
    computed_digest = compute_rules_digest(rules)
    stored_digest = str(edition_meta["snapshot_digest"])
    if verify_digest and computed_digest != stored_digest:
        raise CosmeticDomainError(
            "SNAPSHOT_DIGEST_MISMATCH",
            f"Edition '{edition_meta['edition_id']}' digest mismatch: expected={stored_digest}, got={computed_digest}",
        )

    inci_map: dict[str, list[IngredientRule]] = defaultdict(list)
    cas_map: dict[str, list[IngredientRule]] = defaultdict(list)
    for rule in rules:
        inci_map[rule.inci_name].append(rule)
        if rule.cas:
            cas_map[rule.cas].append(rule)

    return BanlistSnapshot(
        edition_id=str(edition_meta["edition_id"]),
        version=int(edition_meta["version"]),
        status=str(edition_meta["status"]),
        snapshot_digest=stored_digest,
        rules=tuple(sorted(rules, key=lambda r: r.rule_id)),
        by_inci={k: tuple(v) for k, v in inci_map.items()},
        by_cas={k: tuple(v) for k, v in cas_map.items()},
    )


def diff_snapshots(base: BanlistSnapshot, target: BanlistSnapshot) -> EditionDiffSummary:
    """Compare two banlist snapshots to identify added, removed, and limit-changed rules."""
    base_map = {r.rule_id: r for r in base.rules}
    target_map = {r.rule_id: r for r in target.rules}
    added = tuple(sorted(rid for rid in target_map if rid not in base_map))
    removed = tuple(sorted(rid for rid in base_map if rid not in target_map))

    base_by_inci = {r.inci_name: r for r in base.rules}
    target_by_inci = {r.inci_name: r for r in target.rules}
    tightened: list[str] = []
    relaxed: list[str] = []
    for inci, t_rule in sorted(target_by_inci.items()):
        if inci in base_by_inci:
            b_rule = base_by_inci[inci]
            if t_rule.max_percent < b_rule.max_percent:
                tightened.append(f"{inci}:{b_rule.max_percent}->{t_rule.max_percent}")
            elif t_rule.max_percent > b_rule.max_percent:
                relaxed.append(f"{inci}:{b_rule.max_percent}->{t_rule.max_percent}")

    return EditionDiffSummary(
        base_edition_id=base.edition_id,
        target_edition_id=target.edition_id,
        added_rules=added,
        removed_rules=removed,
        tightened_limits=tuple(tightened),
        relaxed_limits=tuple(relaxed),
    )
