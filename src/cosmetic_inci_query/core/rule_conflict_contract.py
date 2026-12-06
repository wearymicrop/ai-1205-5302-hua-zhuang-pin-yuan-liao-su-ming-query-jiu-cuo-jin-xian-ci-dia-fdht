"""Shared regulatory rule conflict types with no intra-package dependencies.

These dataclasses are imported by both the banlist vocabulary store and the
canary release gate. Keeping them in a leaf module avoids a circular import
between the two subpackages while letting every layer (snapshot loader, guard,
ranker, audit receipt, release gate) reference the same conflict shape.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RuleConflict:
    """Deterministic, order-independent contradiction found inside one edition.

    Conflicts are keyed by raw material (INCI + CAS) and dosage form so the same
    contradiction is reported exactly once regardless of rule input order.
    """

    conflict_id: str
    conflict_level: str  # "BLOCKER" | "MAJOR" | "MINOR"
    reason_code: str
    inci_name: str
    cas: str
    product_scope: str
    rule_ids: tuple[str, ...]
    detail: str
    blocks_release: bool
