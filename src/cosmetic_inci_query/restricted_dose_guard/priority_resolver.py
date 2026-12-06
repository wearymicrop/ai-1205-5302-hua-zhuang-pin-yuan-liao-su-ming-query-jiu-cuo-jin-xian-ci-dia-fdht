"""Priority-ordered rule resolver ensuring rule list permutation invariance.

Invariant (regulatory precedence): without an explicit, in-scope exemption, a
PROHIBITED rule can never have its weight lowered by a dosage-form RESTRICTED or
CONDITIONAL_ALLOWED rule, regardless of how specific the dosage-form scope is.
Severity therefore outranks scope specificity in the total-order key. A looser
rule may only win when it is declared as an explicit exemption whose
``exemption_scope`` covers the evaluated dosage form.
"""

from __future__ import annotations

from collections import defaultdict

from cosmetic_inci_query.banlist_vocab_store.contracts import (
    BanTier,
    BanlistSnapshot,
    IngredientRule,
    RuleConflict,
)
from cosmetic_inci_query.banlist_vocab_store.rule_conflict import (
    RELEASE_BLOCKING_LEVELS,
    detect_rule_conflicts,
    rule_is_exemption_for,
)
from cosmetic_inci_query.restricted_dose_guard.contracts import DoseCheckItem, GuardVerdict, RuleDecision

_TIER_SEVERITY: dict[BanTier, int] = {
    BanTier.PROHIBITED: 0,
    BanTier.RESTRICTED: 1,
    BanTier.CONDITIONAL_ALLOWED: 2,
}

_VERDICT_SEVERITY: dict[str, int] = {
    "BLOCKED": 0,
    "DOSAGE_EXCEEDED": 1,
    "WARN_NEAR_LIMIT": 2,
    "PASS": 3,
}

_LEVEL_RANK = {"BLOCKER": 0, "MAJOR": 1, "MINOR": 2}


def rule_priority_key(rule: IngredientRule, product_type: str) -> tuple[int, int, int, int, int, str]:
    """Deterministic total-order key, independent of input rule sequence.

    Tuple layout: ``(applicable_exemption, severity, scope_specificity,
    inapplicable_exemption, regulatory_priority, rule_id)``.

    1. ``applicable_exemption`` first: a rule declared as an explicit exemption
       whose ``exemption_scope`` covers the dosage form being evaluated wins over
       the otherwise global ban, but ONLY on that dosage form. On a non-covered
       form the exemption is demoted (``inapplicable_exemption``) so the
       prohibition remains fully in force.
    2. ``severity`` next guarantees that, absent an applicable exemption, a
       global PROHIBITED rule can never be out-ranked by a merely more specific
       restricted/allowed rule — a plain dosage-form rule cannot lower a ban.
    3. ``scope_specificity`` then breaks ties within the same severity so a
       leave_on 2% cap beats a generic ALL 3% cap.
    """
    exemption = _is_applicable_exemption(rule, product_type)
    applicable_exemption = 0 if exemption else 1
    inapplicable_exemption = 1 if (rule.exemption_scope and not exemption) else 0
    severity = _TIER_SEVERITY.get(rule.tier, 9)
    specificity = 0 if rule.product_scope == product_type else 1
    return (
        applicable_exemption,
        severity,
        specificity,
        inapplicable_exemption,
        rule.regulatory_priority,
        rule.rule_id,
    )


def _is_applicable_exemption(rule: IngredientRule, product_type: str) -> bool:
    """Whether an exemption rule covers the dosage form currently being evaluated."""
    if not rule.exemption_scope:
        return False
    if rule.exemption_scope == "ALL":
        return True
    return rule.exemption_scope == product_type


def evaluate_single_rule(
    rule: IngredientRule,
    percent_ww: float | None,
    product_type: str,
    near_limit_ratio: float = 0.85,
) -> RuleDecision:
    """Evaluate one regulatory rule against a candidate ingredient dosage."""
    pkey = rule_priority_key(rule, product_type)
    is_exemption = _is_applicable_exemption(rule, product_type)
    if rule.tier == BanTier.PROHIBITED and not is_exemption:
        return RuleDecision(
            rule_id=rule.rule_id,
            tier=rule.tier.value,
            product_scope=rule.product_scope,
            max_percent=rule.max_percent,
            regulatory_priority=rule.regulatory_priority,
            priority_key=pkey,
            outcome="BLOCKED",
            reason_code="PROHIBITED_INGREDIENT",
            detail=rule.reason or f"{rule.inci_name} is strictly prohibited",
            is_exemption=False,
        )

    if percent_ww is None:
        return RuleDecision(
            rule_id=rule.rule_id,
            tier=rule.tier.value,
            product_scope=rule.product_scope,
            max_percent=rule.max_percent,
            regulatory_priority=rule.regulatory_priority,
            priority_key=pkey,
            outcome="PASS",
            reason_code="NO_CONCENTRATION_STATED",
            detail=f"{rule.inci_name} max limit {rule.max_percent}% ({rule.product_scope})",
            is_exemption=is_exemption,
        )

    if percent_ww > rule.max_percent + 1e-9:
        return RuleDecision(
            rule_id=rule.rule_id,
            tier=rule.tier.value,
            product_scope=rule.product_scope,
            max_percent=rule.max_percent,
            regulatory_priority=rule.regulatory_priority,
            priority_key=pkey,
            outcome="DOSAGE_EXCEEDED",
            reason_code="DOSAGE_LIMIT_EXCEEDED",
            detail=f"{rule.inci_name} {percent_ww}% exceeds max {rule.max_percent}%",
            is_exemption=is_exemption,
        )

    if rule.max_percent > 0 and percent_ww >= rule.max_percent * near_limit_ratio:
        return RuleDecision(
            rule_id=rule.rule_id,
            tier=rule.tier.value,
            product_scope=rule.product_scope,
            max_percent=rule.max_percent,
            regulatory_priority=rule.regulatory_priority,
            priority_key=pkey,
            outcome="WARN_NEAR_LIMIT",
            reason_code="NEAR_DOSAGE_LIMIT",
            detail=f"{rule.inci_name} {percent_ww}% is >= {near_limit_ratio:.0%} of {rule.max_percent}%",
            is_exemption=is_exemption,
        )

    return RuleDecision(
        rule_id=rule.rule_id,
        tier=rule.tier.value,
        product_scope=rule.product_scope,
        max_percent=rule.max_percent,
        regulatory_priority=rule.regulatory_priority,
        priority_key=pkey,
        outcome="PASS",
        reason_code="COMPLIANT_DOSAGE",
        detail=f"{rule.inci_name} {percent_ww}% within {rule.max_percent}%",
        is_exemption=is_exemption,
    )


def _highest_conflict_level(conflicts: tuple[RuleConflict, ...]) -> str:
    if not conflicts:
        return ""
    return min((c.conflict_level for c in conflicts), key=lambda lvl: _LEVEL_RANK.get(lvl, 9))


def resolve_ingredient_rules(
    item: DoseCheckItem,
    candidate_rules: list[IngredientRule],
    product_type: str,
    near_limit_ratio: float = 0.85,
    snapshot_conflicts: tuple[RuleConflict, ...] = (),
) -> GuardVerdict:
    """Resolve multiple overlapping rules by explicit deterministic priority tuple."""
    applicable = [
        rule for rule in candidate_rules
        if rule.product_scope in {"ALL", product_type}
    ]
    if not applicable:
        return GuardVerdict(
            span_id=item.span_id,
            canonical_inci=item.canonical_inci,
            primary_cas=item.primary_cas,
            percent_ww=item.percent_ww,
            verdict="PASS",
            winning_rule_id="DEFAULT_ALLOW",
            reason_code="NO_RESTRICTING_RULE",
            max_allowed_percent=None,
            conflict_rules=(),
            has_rule_conflict=False,
        )

    # Sort purely by explicit priority_key so input order never alters winner or conflict list.
    decisions = sorted(
        (evaluate_single_rule(r, item.percent_ww, product_type, near_limit_ratio) for r in applicable),
        key=lambda d: d.priority_key,
    )
    winner = decisions[0]

    # Reconcile against the single shared conflict detector output so review,
    # ranking and receipts always report the same graded contradiction set.
    candidate_ids = {r.rule_id for r in applicable}
    matched_conflicts = tuple(
        c for c in snapshot_conflicts if candidate_ids.intersection(c.rule_ids)
    )
    distinct_outcomes = {d.outcome for d in decisions}
    has_conflict = bool(matched_conflicts) or (
        len(decisions) > 1 and (len(distinct_outcomes) > 1 or len({d.max_percent for d in decisions}) > 1)
    )

    # A prohibited winner with no applicable exemption must remain blocked even
    # when a looser dosage-form rule is present; the priority key guarantees it,
    # this assertion documents and defends the invariant.
    exemption_applied = bool(winner.is_exemption)
    if (
        any(r.tier == BanTier.PROHIBITED for r in applicable)
        and not any(_is_applicable_exemption(r, product_type) for r in applicable)
        and winner.outcome != "BLOCKED"
    ):  # pragma: no cover - defensive guard for the core invariant
        raise RuntimeError(
            f"PROHIBITED rule for {item.canonical_inci} was relaxed without an applicable exemption"
        )

    return GuardVerdict(
        span_id=item.span_id,
        canonical_inci=item.canonical_inci,
        primary_cas=item.primary_cas,
        percent_ww=item.percent_ww,
        verdict=winner.outcome,
        winning_rule_id=winner.rule_id,
        reason_code=winner.reason_code,
        max_allowed_percent=winner.max_percent,
        conflict_rules=tuple(decisions),
        has_rule_conflict=has_conflict,
        conflict_level=_highest_conflict_level(matched_conflicts),
        matched_conflicts=matched_conflicts,
        exemption_applied=exemption_applied,
    )


def check_synergy_groups(
    items: list[DoseCheckItem],
    snapshot: BanlistSnapshot,
    product_type: str,
    synergy_caps: dict[str, float],
) -> list[str]:
    """Sum combined concentrations within shared synergy groups and flag group cap violations."""
    group_totals: dict[str, float] = defaultdict(float)
    for item in items:
        if item.percent_ww is None:
            continue
        rules = [
            r for r in snapshot.by_inci.get(item.canonical_inci, ())
            if r.product_scope in {"ALL", product_type} and r.synergy_group
        ]
        if not rules:
            continue
        winner = min(rules, key=lambda r: rule_priority_key(r, product_type))
        group_totals[winner.synergy_group] += item.percent_ww

    violations: list[str] = []
    for group_name, total_pct in sorted(group_totals.items()):
        cap = synergy_caps.get(group_name)
        if cap is not None and total_pct > cap + 1e-9:
            violations.append(f"SYNERGY_CAP_EXCEEDED:{group_name}={round(total_pct, 4)}%>{cap}%")
    return violations


def worst_verdict(verdicts: list[str]) -> str:
    """Pick the strictest overall formula verdict across item and group evaluations."""
    if not verdicts:
        return "PASS"
    return min(verdicts, key=lambda v: _VERDICT_SEVERITY.get(v, 9))


def highest_conflict_level(conflicts: tuple[RuleConflict, ...]) -> str:
    """Public helper returning the strictest conflict level across a set."""
    return _highest_conflict_level(conflicts)


def is_release_blocked(conflicts: tuple[RuleConflict, ...]) -> bool:
    """Whether a conflict set contains any level that must block edition release."""
    return any(c.conflict_level in RELEASE_BLOCKING_LEVELS for c in conflicts)


# Re-exported so callers can run conflict detection without a second import path.
__all__ = [
    "rule_priority_key",
    "evaluate_single_rule",
    "resolve_ingredient_rules",
    "check_synergy_groups",
    "worst_verdict",
    "highest_conflict_level",
    "is_release_blocked",
    "detect_rule_conflicts",
    "rule_is_exemption_for",
]
