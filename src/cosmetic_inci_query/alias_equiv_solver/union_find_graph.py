"""Order-invariant Union-Find equivalence solver and fuzzy INCI corrector."""

from __future__ import annotations

from collections import defaultdict

from cosmetic_inci_query.alias_equiv_solver.contracts import (
    AliasEdge,
    AliasGraphStats,
    EquivClass,
)

DEFAULT_TIER_PRIORITY: dict[str, int] = {
    "CAS": 0,
    "INCI": 1,
    "CN_STD": 2,
    "TRADE": 3,
    "COLLOQUIAL": 4,
}


def normalize_alias_key(term: str) -> str:
    """Normalize an alias string into a case-folded whitespace-collapsed lookup key."""
    return " ".join(term.strip().upper().split())


def char_ngrams(text: str, n: int = 2) -> set[str]:
    """Extract character n-grams for Jaccard similarity."""
    clean = normalize_alias_key(text)
    if len(clean) <= n:
        return {clean} if clean else set()
    return {clean[i:i + n] for i in range(len(clean) - n + 1)}


def levenshtein_distance(a: str, b: str) -> int:
    """Compute exact Wagner-Fischer Levenshtein edit distance."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


class CanonicalUnionFind:
    """Disjoint-set equivalence solver with order-invariant canonical representative selection."""

    def __init__(self, tier_order: list[str] | None = None) -> None:
        if tier_order:
            self.tier_rank = {name.upper(): idx for idx, name in enumerate(tier_order)}
        else:
            self.tier_rank = dict(DEFAULT_TIER_PRIORITY)
        self._parent: dict[str, str] = {}
        self._node_tier: dict[str, str] = {}
        self._node_cas: dict[str, set[str]] = defaultdict(set)
        self._edge_count = 0

    def _ensure_node(self, raw_name: str, tier: str, cas: str = "") -> str:
        key = normalize_alias_key(raw_name)
        if key not in self._parent:
            self._parent[key] = key
            self._node_tier[key] = tier.upper()
        else:
            existing_rank = self.tier_rank.get(self._node_tier[key], 99)
            incoming_rank = self.tier_rank.get(tier.upper(), 99)
            if incoming_rank < existing_rank:
                self._node_tier[key] = tier.upper()
        if cas.strip():
            self._node_cas[key].add(cas.strip())
        return key

    def find(self, key: str) -> str:
        """Find root with iterative path compression."""
        norm = normalize_alias_key(key)
        if norm not in self._parent:
            return norm
        root = norm
        while self._parent[root] != root:
            root = self._parent[root]
        cur = norm
        while self._parent[cur] != root:
            nxt = self._parent[cur]
            self._parent[cur] = root
            cur = nxt
        return root

    def _rep_sort_key(self, key: str) -> tuple[int, str]:
        tier = self._node_tier.get(key, "COLLOQUIAL")
        return (self.tier_rank.get(tier, 99), key)

    def union(self, edge: AliasEdge) -> str:
        """Merge two nodes into one equivalence class, picking deterministic minimum representative."""
        k1 = self._ensure_node(edge.src, edge.src_tier, edge.cas)
        k2 = self._ensure_node(edge.dst, edge.dst_tier, edge.cas)
        self._edge_count += 1
        r1 = self.find(k1)
        r2 = self.find(k2)
        if r1 == r2:
            return r1
        # Deterministic union rule independent of edge insertion order
        winner, loser = (r1, r2) if self._rep_sort_key(r1) <= self._rep_sort_key(r2) else (r2, r1)
        self._parent[loser] = winner
        return winner

    def build_classes(self) -> dict[str, EquivClass]:
        """Materialize all equivalence classes keyed by canonical representative."""
        buckets: dict[str, list[str]] = defaultdict(list)
        for node in sorted(self._parent):
            root = self.find(node)
            buckets[root].append(node)

        classes: dict[str, EquivClass] = {}
        for _, members in buckets.items():
            ordered_members = tuple(sorted(members))
            rep = min(ordered_members, key=self._rep_sort_key)
            cas_set: set[str] = set()
            for m in ordered_members:
                cas_set.update(self._node_cas.get(m, set()))
            cas_tuple = tuple(sorted(cas_set))
            has_conflict = len(cas_tuple) > 1
            classes[rep] = EquivClass(
                representative=rep,
                representative_tier=self._node_tier.get(rep, "COLLOQUIAL"),
                cas_numbers=cas_tuple,
                members=ordered_members,
                has_cas_conflict=has_conflict,
                conflict_code="ALIAS_CAS_CONFLICT" if has_conflict else "",
            )
        return classes

    def stats(self, classes: dict[str, EquivClass]) -> AliasGraphStats:
        """Return graph cardinality and CAS conflict metrics."""
        conflicts = sum(1 for c in classes.values() if c.has_cas_conflict)
        return AliasGraphStats(
            total_nodes=len(self._parent),
            total_classes=len(classes),
            cas_conflict_classes=conflicts,
            edge_count=self._edge_count,
        )


def fuzzy_match_term(
    query_term: str,
    known_terms: list[str],
    min_jaccard: float = 0.42,
    max_edit: int = 2,
) -> tuple[str | None, float]:
    """Find best fuzzy match over known aliases using n-gram Jaccard and edit distance."""
    q_norm = normalize_alias_key(query_term)
    if not q_norm:
        return None, 0.0
    q_grams = char_ngrams(q_norm, n=2)
    best_term: str | None = None
    best_score = 0.0
    for cand in sorted(known_terms):
        c_grams = char_ngrams(cand, n=2)
        union_len = len(q_grams | c_grams)
        jacc = (len(q_grams & c_grams) / union_len) if union_len else 0.0
        dist = levenshtein_distance(q_norm, cand)
        if dist <= max_edit or jacc >= min_jaccard:
            max_len = max(len(q_norm), len(cand), 1)
            score = 0.55 * (1.0 - min(dist, max_len) / max_len) + 0.45 * jacc
            if score > best_score:
                best_score = score
                best_term = cand
    if best_term is None or best_score < 0.40:
        return None, 0.0
    return best_term, round(best_score, 4)
