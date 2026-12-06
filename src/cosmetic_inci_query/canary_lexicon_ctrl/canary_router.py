"""Deterministic FNV-1a canary traffic router and edition state machine."""

from __future__ import annotations

from cosmetic_inci_query.canary_lexicon_ctrl.contracts import (
    CanarySplitPolicy,
    LexiconEdition,
    SwitchDecision,
)

VALID_TRANSITIONS: dict[str, set[str]] = {
    "DRAFT": {"CANARY", "ACTIVE", "RETIRED"},
    "CANARY": {"ACTIVE", "ROLLED_BACK", "CANARY"},
    "ACTIVE": {"RETIRED", "ROLLED_BACK"},
    "ROLLED_BACK": {"DRAFT", "CANARY"},
    "RETIRED": {"ACTIVE", "CANARY"},
}


def fnv1a_bucket_bps(key: str, salt: str = "cosmetic-inci-canary-v1") -> int:
    """Map formulator or session identifier deterministically into [0, 10000) basis points."""
    hval = 0x811C9DC5
    payload = f"{salt}:{key}".encode("utf-8")
    for byte in payload:
        hval ^= byte
        hval = (hval * 0x01000193) & 0xFFFFFFFF
    return hval % 10000


def validate_transition(current_status: str, target_status: str) -> None:
    """Ensure lexicon edition state transitions follow valid governance rules."""
    allowed = VALID_TRANSITIONS.get(current_status, set())
    if target_status not in allowed:
        raise ValueError(f"Illegal edition transition: {current_status} -> {target_status}")


def select_edition_for_request(
    formulator_id: str,
    editions: list[LexiconEdition],
    split_policy: CanarySplitPolicy,
    channel: str = "default",
    force_edition_id: str | None = None,
) -> SwitchDecision:
    """Choose active or canary lexicon edition deterministically without random drift."""
    by_id = {ed.edition_id: ed for ed in editions}
    if force_edition_id and split_policy.allow_force_header and force_edition_id in by_id:
        forced = by_id[force_edition_id]
        return SwitchDecision(
            formulator_id=formulator_id,
            channel=channel,
            bucket_bps=0,
            selected_edition_id=forced.edition_id,
            selected_status=forced.status,
            selected_digest=forced.snapshot_digest,
            is_canary=(forced.status == "CANARY"),
            reason="FORCED_EDITION_OVERRIDE",
        )

    active_list = [ed for ed in editions if ed.status == "ACTIVE"]
    canary_list = sorted((ed for ed in editions if ed.status == "CANARY"), key=lambda e: e.edition_id)

    if not active_list and not canary_list:
        raise ValueError("No ACTIVE or CANARY lexicon edition available for routing")

    bucket = fnv1a_bucket_bps(f"{channel}:{formulator_id}", salt=split_policy.salt)
    if canary_list:
        canary = canary_list[-1]
        threshold = max(0, min(canary.canary_bps, split_policy.max_canary_bps))
        if bucket < threshold or not active_list:
            return SwitchDecision(
                formulator_id=formulator_id,
                channel=channel,
                bucket_bps=bucket,
                selected_edition_id=canary.edition_id,
                selected_status=canary.status,
                selected_digest=canary.snapshot_digest,
                is_canary=True,
                reason=f"CANARY_BUCKET_HIT({bucket}<{threshold})",
            )

    active = active_list[0]
    return SwitchDecision(
        formulator_id=formulator_id,
        channel=channel,
        bucket_bps=bucket,
        selected_edition_id=active.edition_id,
        selected_status=active.status,
        selected_digest=active.snapshot_digest,
        is_canary=False,
        reason="STABLE_ACTIVE_ROUTE",
    )
