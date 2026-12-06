> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# cosmetic_inci_query (5302)

Pure Python 3.11 standard library engine for cosmetic raw-material colloquial alias query normalization, equivalence graph rewriting, canary banlist lexicon activation, concentration limit guarding, and auditable blocking receipt generation.

## Architecture

- `src/cosmetic_inci_query/core/lexicon_db.py`: SQLite WAL persistence manager for lexicon editions, banlist rules, rewrite cache metadata, and audit receipts.
- `src/cosmetic_inci_query/inci_span_parser/`: Character-exact NFKC/emoji/full-width lexer and concentration extractor (`[start, end)` original span alignment).
- `src/cosmetic_inci_query/alias_equiv_solver/`: Order-invariant Union-Find equivalence class solver and fuzzy INCI corrector.
- `src/cosmetic_inci_query/banlist_vocab_store/`: Versioned prohibited/restricted ingredient vocabulary snapshot store with SHA-256 digest checks, order-independent rule conflict grading (`rule_conflict.py`: BLOCKER/MAJOR/MINOR), explicit dosage-form exemption support, and tier-grade vs per-scope limit edition diffing.
- `src/cosmetic_inci_query/restricted_dose_guard/`: Severity-first multi-rule dose & leave-on/rinse-off blocker. Without an applicable `exemption_scope`, a PROHIBITED rule can never be lowered by a dosage-form restriction; graded conflicts and the release decision flow into block tickets.
- `src/cosmetic_inci_query/canary_lexicon_ctrl/`: Optimistic-locked canary/active lexicon controller and FNV-1a router. The release gate (`inspect_rule_conflicts` / `evaluate_release_gate`) blocks activation/promotion of editions carrying BLOCKER/MAJOR contradictions (`RULE_CONFLICT_RELEASE_BLOCKED`, HTTP 409) without partial cutover.
- `src/cosmetic_inci_query/formula_query_ranker/`: LogSumExp-stabilized beam search INCI rewrite graph ranker with n-gram anti-repeat, legal node transition masks, config-hash cache invalidation, and empty-positive safe IR evaluation.
- `src/cosmetic_inci_query/inci_audit_vault/`: Cross-module propagation verifier and persistent audit receipt vault.
- `src/cosmetic_inci_query/cli.py`: Structured JSON CLI (`demo`, `degraded`, `rewrite`, `canary`, `audit`).
- `src/cosmetic_inci_query/server.py`: Standard library `ThreadingHTTPServer` HTTP API (`GET /healthz`, `GET /routes`, and module endpoints on port `18402`).

## Quick Verification

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
PYTHONPATH=src python3 -m cosmetic_inci_query.cli demo
PYTHONPATH=src python3 -m cosmetic_inci_query.cli degraded
```
