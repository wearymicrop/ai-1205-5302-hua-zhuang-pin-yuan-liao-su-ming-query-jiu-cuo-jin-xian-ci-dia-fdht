"""Union-Find alias equivalence solver subpackage."""

from cosmetic_inci_query.alias_equiv_solver.contracts import (
    AliasEdge,
    AliasGraphStats,
    CanonicalMapping,
    EquivClass,
)
from cosmetic_inci_query.alias_equiv_solver.service import AliasEquivSolverService

__all__ = [
    "AliasEdge",
    "AliasEquivSolverService",
    "AliasGraphStats",
    "CanonicalMapping",
    "EquivClass",
]
