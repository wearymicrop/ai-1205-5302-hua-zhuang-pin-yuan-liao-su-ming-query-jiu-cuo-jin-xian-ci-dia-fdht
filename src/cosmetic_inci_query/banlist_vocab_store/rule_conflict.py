"""Order-independent detection and grading of contradictory banlist rules.

This module is the single source of truth shared by the snapshot loader, the
dose guard, the rewrite ranker (via the guard verdict), the audit receipt, and
the canary release gate. Keeping conflict detection here guarantees that
review, ranking, and reconciliation always reconcile against the same
contradiction set instead of each layer deriving its own.

Grading policy
--------------
- ``BLOCKER``: an effective PROHIBITED rule is contradicted by a *non-exempt*
  looser rule on the same raw material and dosage form. A prohibition may only
  be relaxed by an explicit exemption (``exemption_scope``). This level blocks
  publication and keeps the ingredient prohibited.
- ``MAJOR``: two non-prohibited rules disagree in severity tier (e.g. a
  RESTRICTED limit contradicted by a CONDITIONAL_ALLOWED rule) without an
  explicit exemption. The stricter rule wins at runtime, but the edition must
  not be released until the contradiction is resolved.
- ``MINOR``: same-tier rules specify different numeric limits for the same
  dosage form. The tighter limit wins deterministically; the contradiction is
  surfaced for review but does not block release.
"""

from __future__ import annotations

from collections import defaultdict
from itertools import combinations

from cosmetic_inci_query.banlist_vocab_store.contracts import (
    BanTier,
    IngredientRule,
    TIER_SEVERITY_RANK,
)
from cosmetic_inci_query.core.rule_conflict_contract import RuleConflict

VALID_SCOPES = {"ALL", "leave_on", "rinse_off"}

# Release is blocked while any of these levels is present.
RELEASE_BLOCKING_LEVELS = frozenset({"BLOCKER", "MAJOR"})


def rule_is_exemption_for(exemption: IngredientRule, prohibited: IngredientRule) -> bool:
    """Return True when ``exemption`` is an explicit, in-scope relaxation.

    A rule counts as an exemption only when it carries a non-empty
    ``exemption_scope`` that covers at least one dosage form on which the
    prohibited rule applies. Merely having a looser tier or a product_scope
    match is never enough, which keeps a plain restricted/allowed rule from
    ever lowering the weight of a ban.
    """
    if not exemption.exemption_scope:
        return False
    if exemption.inci_name != prohibited.inci_name:
        return False
    # A CAS-bearing exemption must reference the same raw material identity.
    if prohibited.cas and exemption.cas and exemption.cas != prohibited.cas:
        return False
    if exemption.exemption_scope not in VALID_SCOPES:
        return False
    if prohibited.product_scope not in VALID_SCOPES:
        return False
    # A global (ALL) ban may be relaxed on a specific dosage form; a specific
    # dosage-form ban can only be relaxed by an exemption covering that form.
    if prohibited.product_scope == "ALL":
        return True
    if exemption.exemption_scope == "ALL":
        return True
    return exemption.exemption_scope == prohibited.product_scope


def _scope_overlaps(a: IngredientRule, b: IngredientRule) -> bool:
    """Whether two rules can simultaneously apply to at least one dosage form."""
    if a.product_scope == "ALL" or b.product_scope == "ALL":
        return True
    return a.product_scope == b.product_scope


def _same_effective_scope(a: IngredientRule, b: IngredientRule) -> bool:
    """Whether two rules constrain the exact same dosage-form bucket.

    An ALL rule and a specific-form rule are layered constraints on different
    buckets (the generic cap vs the form-specific cap), so divergent limits
    between them are intentional, not a contradiction. Only rules landing on the
    same effective bucket with mismatched same-tier limits are flagged.
    """
    return _effective_scope(a) == _effective_scope(b)


def _effective_scope(rule: IngredientRule) -> str:
    """Dosage-form bucket used to key contradictions deterministically."""
    return rule.product_scope if rule.product_scope in VALID_SCOPES else "ALL"


def _grade_pair(
    stricter: IngredientRule,
    looser: IngredientRule,
) -> tuple[str, str, bool] | None:
    """Grade a contradictory ordered pair (stricter first). None if not a conflict."""
    if not _scope_overlaps(stricter, looser):
        return None
    if stricter.tier == looser.tier:
        # Same tier: divergent limits only contradict when they bind the same
        # dosage-form bucket; generic-vs-form layering is legitimate.
        if not _same_effective_scope(stricter, looser):
            return None
        if abs(stricter.max_percent - looser.max_percent) <= 1e-9:
            return None
        return "MINOR", "DIVERGENT_LIMIT_SAME_TIER", False

    # Different tiers: the looser rule must be an explicit exemption, otherwise
    # it is illegally lowering the weight of a stricter rule.
    if rule_is_exemption_for(looser, stricter):
        # Explicit, in-scope exemption: legitimate special case, not a conflict.
        return None
    if stricter.tier == BanTier.PROHIBITED:
        return "BLOCKER", "PROHIBITION_WEIGHT_LOWERED_WITHOUT_EXEMPTION", True
    return "MAJOR", "TIER_CONFLICT_WITHOUT_EXEMPTION", True


def detect_rule_conflicts(rules: list[IngredientRule] | tuple[IngredientRule, ...]) -> tuple[RuleConflict, ...]:
    """Detect and grade every contradiction, deterministically and order-independently."""
    # Group by raw material identity so ingredient and dosage form are never
    # conflated during comparison.
    groups: dict[tuple[str, str], list[IngredientRule]] = defaultdict(list)
    for rule in rules:
        groups[(rule.inci_name, rule.cas)].append(rule)

    found: dict[str, RuleConflict] = {}
    for (inci_name, cas), group in sorted(groups.items()):
        ordered = sorted(group, key=lambda r: r.rule_id)
        for a, b in combinations(ordered, 2):
            rank_a = TIER_SEVERITY_RANK.get(a.tier, 9)
            rank_b = TIER_SEVERITY_RANK.get(b.tier, 9)
            if rank_a <= rank_b:
                stricter, looser = a, b
            else:
                stricter, looser = b, a
            graded = _grade_pair(stricter, looser)
            if graded is None:
                continue
            level, reason_code, blocks = graded
            scope = _effective_scope(stricter)
            rule_ids = tuple(sorted((stricter.rule_id, looser.rule_id)))
            conflict_id = f"{reason_code}:{inci_name}:{scope}:{'+'.join(rule_ids)}"
            # Deterministically keep the highest level if the same pair surfaces
            # through more than one scope bucket.
            existing = found.get(conflict_id)
            if existing is not None and _level_rank(existing.conflict_level) <= _level_rank(level):
                continue
            detail = (
                f"{inci_name} ({cas or 'NO-CAS'}) scope={scope}: stricter rule "
                f"{stricter.rule_id}[{stricter.tier.value}@{stricter.max_percent}%] vs looser "
                f"{looser.rule_id}[{looser.tier.value}@{looser.max_percent}%] "
                f"without an applicable exemption"
            )
            found[conflict_id] = RuleConflict(
                conflict_id=conflict_id,
                conflict_level=level,
                reason_code=reason_code,
                inci_name=inci_name,
                cas=cas,
                product_scope=scope,
                rule_ids=rule_ids,
                detail=detail,
                blocks_release=blocks,
            )

    return tuple(sorted(found.values(), key=lambda c: c.conflict_id))


def _level_rank(level: str) -> int:
    order = {"BLOCKER": 0, "MAJOR": 1, "MINOR": 2}
    return order.get(level, 9)


def has_release_blocking_conflict(conflicts: tuple[RuleConflict, ...]) -> bool:
    """Whether the conflict set contains any level that must block publication."""
    return any(c.conflict_level in RELEASE_BLOCKING_LEVELS for c in conflicts)
