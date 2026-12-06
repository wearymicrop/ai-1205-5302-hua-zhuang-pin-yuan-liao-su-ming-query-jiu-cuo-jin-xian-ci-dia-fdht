# 系统设计文档 · 化妆品原料俗名查询纠错与禁限词典灰度（`cosmetic_inci_query`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：针对配方师含俗名、全角符号与浓度的原料检索词，执行字符级精确切片、并查集等价类消歧、SQLite WAL 乐观锁灰度词典切流、规则优先级裁决、数值稳定约束束搜索改写图排序与审计核验单持久化。
- 使用者与场景：化妆品配方研发人员与合规审核工程师在配方试样阶段验证俗称原料的标准 INCI 映射、浓度限量阻断与灰度新规切流影响。
- **业务对象与输出**：对象：配方师护肤品原料俗称查询词与禁限用成分灰度词典；结果：标准 INCI 原料等价改写图与高危禁添成分阻断单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 查询字符切片与浓度解析 | 解析混排查询并保留原始字符 `[start, end)` 切片与浓度换算 | `POST /api/span/parse` | `src/cosmetic_inci_query/inci_span_parser/contracts.py` `src/cosmetic_inci_query/inci_span_parser/offset_lexer.py` `src/cosmetic_inci_query/inci_span_parser/service.py` | `tests/test_inci_span_parser.py` |
| 原料俗名等价类消歧 | 构建顺序无关并查集等价类并做模糊拼写纠错 | `POST /api/alias/resolve` | `src/cosmetic_inci_query/alias_equiv_solver/contracts.py` `src/cosmetic_inci_query/alias_equiv_solver/union_find_graph.py` `src/cosmetic_inci_query/alias_equiv_solver/service.py` | `tests/test_alias_equiv_solver.py` |
| 灰度词典版本切流控制 | 乐观锁切换灰版/现行词典并按 FNV-1a 分桶路由 | `POST /api/canary/switch` | `src/cosmetic_inci_query/canary_lexicon_ctrl/contracts.py` `src/cosmetic_inci_query/canary_lexicon_ctrl/canary_router.py` `src/cosmetic_inci_query/canary_lexicon_ctrl/service.py` | `tests/test_canary_lexicon_ctrl.py` |
| 禁限用词典快照仓储 | 加载指定版本规则快照并校验 SHA-256 摘要与版本差异 | `GET /api/banlist/snapshot` | `src/cosmetic_inci_query/banlist_vocab_store/contracts.py` `src/cosmetic_inci_query/banlist_vocab_store/vocab_snapshot.py` `src/cosmetic_inci_query/banlist_vocab_store/service.py` | `tests/test_banlist_vocab_store.py` |
| 限用剂量与禁添阻断门 | 按显式优先级元组裁决多规则冲突并校验协同组总浓度 | `POST /api/guard/check` | `src/cosmetic_inci_query/restricted_dose_guard/contracts.py` `src/cosmetic_inci_query/restricted_dose_guard/priority_resolver.py` `src/cosmetic_inci_query/restricted_dose_guard/service.py` | `tests/test_restricted_dose_guard.py` |
| 配方改写图束搜索精排 | 数值稳定约束束搜索生成改写路径、配置哈希缓存失效与指标评测 | `POST /api/rank/rewrite` | `src/cosmetic_inci_query/formula_query_ranker/contracts.py` `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py` `src/cosmetic_inci_query/formula_query_ranker/service.py` | `tests/test_formula_query_ranker.py` |
| 合规审计核验单存证 | 校验跨模块版本摘要一致性并持久化及对账审计单 | `GET /api/audit/reconcile` | `src/cosmetic_inci_query/inci_audit_vault/contracts.py` `src/cosmetic_inci_query/inci_audit_vault/receipt_journal.py` `src/cosmetic_inci_query/inci_audit_vault/service.py` | `tests/test_inci_audit_vault.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 同一原料同时命中通用放行、停用与驻留限量多条规则；直觉处理易导致：按规则遍历顺序覆盖结论，结果随列表顺序摇摆 | 构造 `(specificity, severity, regulatory_priority, rule_id)` 全序优先级键统一裁决并记录冲突 | `src/cosmetic_inci_query/restricted_dose_guard/priority_resolver.py:105` | `tests/test_restricted_dose_guard.py::TestRestrictedDoseGuard::test_rule_order_permutation_invariance` |
| 实体等价类归并一致性 | 俗名、商品名、CAS 边按不同顺序注入等价类图；直觉处理易导致：后插入节点覆盖代表元，或漏报跨 CAS 桥接冲突 | 并查集按固定层级优先级选取代表元并检出 `ALIAS_CAS_CONFLICT` | `src/cosmetic_inci_query/alias_equiv_solver/union_find_graph.py:99` | `tests/test_alias_equiv_solver.py::TestAliasEquivSolver::test_order_invariant_union_find_representative` |
| 并发更新乐观锁冲突拦截 | 灰度激活或全量晋升期间携带过期版本号并发提交；直觉处理易导致：后发请求覆盖新词典状态造成版本回退 | SQLite WAL 事务内校验 `expected_version == actual_version` 并抛出 `StaleEditionError` | `src/cosmetic_inci_query/canary_lexicon_ctrl/service.py:69` | `tests/test_canary_lexicon_ctrl.py::TestCanaryLexiconCtrl::test_optimistic_lock_rejects_stale_version` |
| 极端得分数值溢出稳定性 | 改写路径出现极端对数分值 `±500`；直觉处理易导致：直接计算 `exp(x)` 产生 `inf`/`nan` | 最大值平移 `LogSumExp` 与稳定 `Softmax`，与高精度 `Decimal` 误差 `<1e-6` | `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py:25` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_extreme_logits_logsumexp_and_decimal_parity` |
| 空集与零正样本安全评测 | 评测样本出现无相关标准原料的空正例查询；直觉处理易导致：计算 `Recall`/`MRR`/`F1` 时触发 `0/0` 崩溃 | 空正例查询显式标记 `EMPTY_POSITIVES` 并仅对非空查询聚合宏观指标 | `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py:198` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_empty_positive_queries_avoid_zero_division` |
| 多字节混排与偏移映射保真 | 含全角字母、连字、组合音调符与 Emoji 混排检索词；直觉处理易导致：`NFKC` 归一后直接切片造成原文字符偏移错位 | 构建逐字符原串 `[start, end)` 映射表，连字与组合符精确绑定原字符区间 | `src/cosmetic_inci_query/inci_span_parser/offset_lexer.py:42` | `tests/test_inci_span_parser.py::TestInciSpanParser::test_nfkc_emoji_combining_offset_alignment` |
| 禁用被剂型限用压低（无豁免） | 同原料兼有全局禁用与剂型限用条款，剂型条款因专属度更高而胜出，把禁用词排入改写候选池；直觉处理易导致：合法安全红线被局部条款放行 | 优先级键以「适用豁免→严重度→剂型专属度」排序，无适用豁免时 `PROHIBITED` 在任意剂型都不被降权；豁免须经显式 `exemption_scope` 且仅在覆盖剂型生效 | `src/cosmetic_inci_query/restricted_dose_guard/priority_resolver.py:48` | `tests/test_prohibition_exemption.py::TestProhibitionExemptionPrecedence::test_dosage_form_restriction_cannot_lower_global_prohibition` |
| 规则库矛盾条款的全量切换风险 | 规则库含互相矛盾的禁用与放行条款；直觉处理易导致：按版本整体切换后静默放行禁用原料 | 激活/晋升前用与守卫相同的检测器分级（BLOCKER/MAJOR/MINOR），存在阻断级冲突即抛 `ReleaseGateError` 且无部分状态变更；审查、排序、回执共用同一冲突明细 | `src/cosmetic_inci_query/canary_lexicon_ctrl/service.py:70` | `tests/test_release_gate.py::TestReleaseGate::test_activate_canary_blocked_without_state_mutation` |
| 原料等级与剂型限额混淆 | 版本对比按 INCI 名去重，忽略一原料多剂型规则；直觉处理易导致：把剂型限额变动误判为原料等级升降 | 按稳定 `rule_id` 匹配，分别产出 `TierGradeChange`（原料维度）与 `ScopeLimitChange`（剂型维度） | `src/cosmetic_inci_query/banlist_vocab_store/vocab_snapshot.py:104` | `tests/test_conflict_reconciliation.py::TestEditionDiffSeparatesGradeAndScope::test_diff_reports_tier_grade_and_scope_limit_separately` |
| 束搜索预算与合法序列约束 | 束搜索输出空改写、重复词循环或把禁用成分纳入合法路径；直觉处理易导致：无转移掩码时输出非法路径或无限重复同一成分 | 长度归一化得分 + 2-gram 重复阻断 + `LEGAL_TRANSITIONS` 屏蔽 `PROHIBITED_INCI` | `src/cosmetic_inci_query/formula_query_ranker/beam_rewriter.py:71` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_beam_search_masks_prohibited_nodes_and_avoids_empty_or_repeats` |
| 版本与参数变更缓存自动失效 | 灰度词典切流或束搜索参数调整后仍命中旧改写缓存；直觉处理易导致：静默复用旧版本改写路径导致合规拦截失效 | 缓存键绑定 `(edition_digest, policy_hash, algo_version)` 并校验阶段 DAG 无环 | `src/cosmetic_inci_query/formula_query_ranker/service.py:75` | `tests/test_formula_query_ranker.py::TestFormulaQueryRanker::test_cache_invalidates_when_edition_digest_or_policy_changes` |

## 4. 核心不变式与一致性约束

- 版本传播不变量：从 `canary_lexicon_ctrl` 路由选版到 `banlist_vocab_store` 加载快照、`restricted_dose_guard` 阻断裁决、`formula_query_ranker` 改写排序及 `inci_audit_vault` 审计单落盘，全程保持 `edition_id` 与 `edition_digest` 逐字一致。
- 数值与顺序不变量：`LogSumExp` 相对高精度参考误差 `< 1e-6`；打乱别名边与规则表顺序后，等价类代表元与阻断裁决保持完全一致。
- 禁用红线不变量：无适用豁免时，`PROHIBITED` 规则的裁决在任意剂型下恒为 `BLOCKED`，且对应原料在改写候选池中恒被掩码（`PROHIBITED_INCI`），审计回执 `blocked_ingredients` 与排序路径不含该原料。
- 冲突对账不变量：`BanlistSnapshot.conflicts`、`BlockTicket.rule_conflicts`、排序掩码集合与审计回执 `rule_conflicts` 由同一 `detect_rule_conflicts` 输出生成，`conflict_level` 与 `release_blocked` 在三层完全一致；含 `BLOCKER`/`MAJOR` 的版本无法进入 `CANARY`/`ACTIVE`。

## 5. 运行边界与非目标范围

- 当前版本不包含多语言日韩文化妆品俗名专用形态学切分词典，主要面向中文、英文与常见全角/拉丁混排 INCI 检索词。
