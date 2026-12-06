# 架构与核心设计 · cosmetic_inci_query (5302)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：针对配方师含俗名、全角符号与浓度的原料检索词，执行字符级精确切片、并查集等价类消歧、SQLite WAL 乐观锁灰度词典切流、规则优先级裁决、数值稳定约束束搜索改写图排序与审计核验单持久化。
- **业务场景**：化妆品配方研发人员与合规审核工程师在配方试样阶段验证俗称原料的标准 INCI 映射、浓度限量阻断与灰度新规切流影响。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 解析混排查询并保留原始字符 `[start, end)` 切片与浓度换算 | `POST /api/span/parse` | `src/cosmetic_inci_query/inci_span_parser/contracts.py` `src/cosmetic_inci_query/inci_span_parser/offset_lexer.py` `src/cosmetic_inci_query/inci_span_parser/service.py` | `tests/test_inci_span_parser.py` |
| `原料俗名等价类消歧` | 构建顺序无关并查集等价类并做模糊拼写纠错 | `src/cosmetic_inci_query/alias_equiv_solver/contracts.py` `src/cosmetic_inci_query/alias_equiv_solver/union_find_graph.py` `src/cosmetic_inci_query/alias_equiv_solver/service.py` | `tests/test_alias_equiv_solver.py` |
| `灰度词典版本切流控制` | 乐观锁切换灰版/现行词典并按 FNV-1a 分桶路由 | `src/cosmetic_inci_query/canary_lexicon_ctrl/contracts.py` `src/cosmetic_inci_query/canary_lexicon_ctrl/canary_router.py` `src/cosmetic_inci_query/canary_lexicon_ctrl/service.py` | `tests/test_canary_lexicon_ctrl.py` |
| `禁限用词典快照仓储` | 加载指定版本规则快照并校验 SHA-256 摘要与版本差异 | `src/cosmetic_inci_query/banlist_vocab_store/contracts.py` `src/cosmetic_inci_query/banlist_vocab_store/vocab_snapshot.py` `src/cosmetic_inci_query/banlist_vocab_store/service.py` | `tests/test_banlist_vocab_store.py` |
| `限用剂量与禁添阻断门` | 按显式优先级元组裁决多规则冲突并校验协同组总浓度 | `src/cosmetic_inci_query/restricted_dose_guard/contracts.py` `src/cosmetic_inci_query/restricted_dose_guard/priority_resolver.py` `src/cosmetic_inci_query/restricted_dose_guard/service.py` | `tests/test_restricted_dose_guard.py` |
| `配方改写图束搜索精排` | 数值稳定约束束搜索生成改写路径、配置哈希缓存失效与指标评测 | `src/cosmetic_inci_query/formula_query_ranker/contracts.py` `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py` `src/cosmetic_inci_query/formula_query_ranker/service.py` | `tests/test_formula_query_ranker.py` |
| `合规审计核验单存证` | 校验跨模块版本摘要一致性并持久化及对账审计单 | `src/cosmetic_inci_query/inci_audit_vault/contracts.py` `src/cosmetic_inci_query/inci_audit_vault/receipt_journal.py` `src/cosmetic_inci_query/inci_audit_vault/service.py` | `tests/test_inci_audit_vault.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一原料同时命中通用放行、停用与驻留限量多条规则：构造 `(specificity, severity, regulatory_priority, rule_id)` 全序优先级键统一裁决并记录冲突 | `src/cosmetic_inci_query/restricted_dose_guard/priority_resolver.py:105` | `tests/test_restricted_dose_guard.py::TestRestrictedDoseGuard::test_rule_order_permutation_invariance` |
| INV-02 | 俗名、商品名、CAS 边按不同顺序注入等价类图：并查集按固定层级优先级选取代表元并检出 `ALIAS_CAS_CONFLICT` | `src/cosmetic_inci_query/alias_equiv_solver/union_find_graph.py:99` | `tests/test_alias_equiv_solver.py::TestAliasEquivSolver::test_order_invariant_union_find_representative` |
| INV-03 | 灰度激活或全量晋升期间携带过期版本号并发提交：SQLite WAL 事务内校验 `expected_version == actual_version` 并抛出 `StaleEditionError` | `src/cosmetic_inci_query/canary_lexicon_ctrl/service.py:69` | `tests/test_canary_lexicon_ctrl.py::TestCanaryLexiconCtrl::test_optimistic_lock_rejects_stale_version` |
| INV-04 | 改写路径出现极端对数分值 `±500`：最大值平移 `LogSumExp` 与稳定 `Softmax`，与高精度 `Decimal` 误差 `<1e-6` | `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py:25` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_extreme_logits_logsumexp_and_decimal_parity` |
| INV-05 | 评测样本出现无相关标准原料的空正例查询：空正例查询显式标记 `EMPTY_POSITIVES` 并仅对非空查询聚合宏观指标 | `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py:198` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_empty_positive_queries_avoid_zero_division` |
| INV-06 | 含全角字母、连字、组合音调符与 Emoji 混排检索词：构建逐字符原串 `[start, end)` 映射表，连字与组合符精确绑定原字符区间 | `src/cosmetic_inci_query/inci_span_parser/offset_lexer.py:42` | `tests/test_inci_span_parser.py::TestInciSpanParser::test_nfkc_emoji_combining_offset_alignment` |
| INV-07 | 束搜索输出空改写、重复词循环或把禁用成分纳入合法路径：长度归一化得分 + 2-gram 重复阻断 + `LEGAL_TRANSITIONS` 屏蔽 `PROHIBITED_INCI` | `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py:71` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_beam_search_masks_prohibited_nodes_and_avoids_empty_or_repeats` |
| INV-08 | 灰度词典切流或束搜索参数调整后仍命中旧改写缓存：缓存键绑定 `(edition_digest, policy_hash, algo_version)` 并校验阶段 DAG 无环 | `src/cosmetic_inci_query/formula_query_ranker/service.py:75` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_cache_invalidates_when_edition_digest_or_policy_changes` |
| INV-09 | 全局禁用被无豁免的剂型限用条款压低并把禁用词排入候选池：优先级键按「适用豁免→严重度→剂型专属度」裁决，无豁免时禁用不被降权，豁免须显式 `exemption_scope` 且仅覆盖剂型生效 | `src/cosmetic_inci_query/restricted_dose_guard/priority_resolver.py:48` | `tests/test_prohibition_exemption.py::TestProhibitionExemptionPrecedence` |
| INV-10 | 规则库含矛盾条款被全量切换静默放行：激活/晋升前运行统一冲突检测，BLOCKER/MAJOR 抛 `ReleaseGateError` 阻断且无部分状态变更，审查/排序/回执共用同一 `RuleConflict` 明细 | `src/cosmetic_inci_query/canary_lexicon_ctrl/service.py:70` | `tests/test_release_gate.py::TestReleaseGate` |
| INV-11 | 词典比对混淆原料等级与剂型限额：按 `rule_id` 匹配并分别产出 `TierGradeChange` 与 `ScopeLimitChange`，原料与剂型双键区分 | `src/cosmetic_inci_query/banlist_vocab_store/vocab_snapshot.py:104` | `tests/test_conflict_reconciliation.py::TestEditionDiffSeparatesGradeAndScope` |
