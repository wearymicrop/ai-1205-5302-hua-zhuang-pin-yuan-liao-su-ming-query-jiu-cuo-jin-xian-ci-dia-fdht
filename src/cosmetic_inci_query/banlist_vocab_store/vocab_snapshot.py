"""Snapshot indexing, SHA-256 integrity verification, and edition delta diffing."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from cosmetic_inci_query.banlist_vocab_store.contracts import (
    BanTier,
    BanlistSnapshot,
    EditionDiffSummary,
    IngredientRule,
    ScopeLimitChange,
    TierGradeChange,
    TIER_SEVERITY_RANK,
)
from cosmetic_inci_query.banlist_vocab_store.rule_conflict import (
    detect_rule_conflicts,
    has_release_blocking_conflict,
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
        exemption_scope=str(raw.get("exemption_scope", "")).strip(),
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
            "exemption_scope": r.exemption_scope,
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

    conflicts = detect_rule_conflicts(rules)
    return BanlistSnapshot(
        edition_id=str(edition_meta["edition_id"]),
        version=int(edition_meta["version"]),
        status=str(edition_meta["status"]),
        snapshot_digest=stored_digest,
        rules=tuple(sorted(rules, key=lambda r: r.rule_id)),
        by_inci={k: tuple(v) for k, v in inci_map.items()},
        by_cas={k: tuple(v) for k, v in cas_map.items()},
        conflicts=conflicts,
        has_blocking_conflict=has_release_blocking_conflict(conflicts),
    )


def diff_snapshots(base: BanlistSnapshot, target: BanlistSnapshot) -> EditionDiffSummary:
    """Compare two banlist snapshots, separating tier grades from per-scope limits.

    Matching is done by ``rule_id`` (stable rule identity) rather than INCI name,
    because one raw material legitimately carries several dosage-form rules.
    Tier severity changes are reported separately from per-dosage-form
    concentration limit changes so ingredient grade and dosage-form quota never
    get conflated.
    """
    base_map = {r.rule_id: r for r in base.rules}
    target_map = {r.rule_id: r for r in target.rules}
    added = tuple(sorted(rid for rid in target_map if rid not in base_map))
    removed = tuple(sorted(rid for rid in base_map if rid not in target_map))

    scope_changes: list[ScopeLimitChange] = []
    tier_changes: list[TierGradeChange] = []
    tightened_legacy: list[str] = []
    relaxed_legacy: list[str] = []

    for rid in sorted(set(base_map) & set(target_map)):
        b_rule = base_map[rid]
        t_rule = target_map[rid]

        # Ingredient-level severity grade movement (independent of dosage form).
        if b_rule.tier != t_rule.tier:
            base_rank = TIER_SEVERITY_RANK.get(b_rule.tier, 9)
            target_rank = TIER_SEVERITY_RANK.get(t_rule.tier, 9)
            direction = "UPGRADED" if target_rank < base_rank else "DOWNGRADED"
            tier_changes.append(
                TierGradeChange(
                    inci_name=t_rule.inci_name,
                    cas=t_rule.cas,
                    rule_id=rid,
                    base_tier=b_rule.tier.value,
                    target_tier=t_rule.tier.value,
                    direction=direction,
                )
            )

        # Per-dosage-form concentration quota movement.
        if abs(b_rule.max_percent - t_rule.max_percent) > 1e-9:
            direction = "TIGHTENED" if t_rule.max_percent < b_rule.max_percent else "RELAXED"
            scope_changes.append(
                ScopeLimitChange(
                    rule_id=rid,
                    inci_name=t_rule.inci_name,
                    product_scope=t_rule.product_scope,
                    base_max_percent=b_rule.max_percent,
                    target_max_percent=t_rule.max_percent,
                    direction=direction,
                )
            )
            legacy_label = f"{t_rule.inci_name}[{t_rule.product_scope}]:{b_rule.max_percent}->{t_rule.max_percent}"
            if direction == "TIGHTENED":
                tightened_legacy.append(legacy_label)
            else:
                relaxed_legacy.append(legacy_label)

    return EditionDiffSummary(
        base_edition_id=base.edition_id,
        target_edition_id=target.edition_id,
        added_rules=added,
        removed_rules=removed,
        tightened_limits=tuple(sorted(tightened_legacy)),
        relaxed_limits=tuple(sorted(relaxed_legacy)),
        scope_limit_changes=tuple(sorted(scope_changes, key=lambda c: (c.inci_name, c.product_scope, c.rule_id))),
        tier_grade_changes=tuple(sorted(tier_changes, key=lambda c: (c.inci_name, c.rule_id))),
    )
