"""Priority-ordered rule resolver ensuring rule list permutation invariance."""

from __future__ import annotations

from collections import defaultdict

from cosmetic_inci_query.banlist_vocab_store.contracts import BanTier, BanlistSnapshot, IngredientRule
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


def rule_priority_key(rule: IngredientRule, product_type: str) -> tuple[int, int, int, str]:
    """Compute deterministic total-order sort key independent of input rule sequence."""
    # Exact product_scope match (leave_on/rinse_off) beats generic "ALL"
    specificity = 0 if rule.product_scope == product_type else 1
    severity = _TIER_SEVERITY.get(rule.tier, 9)
    return (specificity, severity, rule.regulatory_priority, rule.rule_id)


def evaluate_single_rule(
    rule: IngredientRule,
    percent_ww: float | None,
    product_type: str,
    near_limit_ratio: float = 0.85,
) -> RuleDecision:
    """Evaluate one regulatory rule against a candidate ingredient dosage."""
    pkey = rule_priority_key(rule, product_type)
    if rule.tier == BanTier.PROHIBITED:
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
    )


def resolve_ingredient_rules(
    item: DoseCheckItem,
    candidate_rules: list[IngredientRule],
    product_type: str,
    near_limit_ratio: float = 0.85,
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

    # Sort purely by explicit priority_key so input order never alters winner or conflict list
    decisions = sorted(
        (evaluate_single_rule(r, item.percent_ww, product_type, near_limit_ratio) for r in applicable),
        key=lambda d: d.priority_key,
    )
    winner = decisions[0]
    distinct_outcomes = {d.outcome for d in decisions}
    has_conflict = len(decisions) > 1 and (len(distinct_outcomes) > 1 or len({d.max_percent for d in decisions}) > 1)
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
