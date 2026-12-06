# 规格契约与不变量规范 · cosmetic_inci_query (5302)

## 1. 领域契约与核心数据结构

1. **字符偏移契约（`inci_span_parser`）**：
   - 输入原始查询字符串 $Q_{\text{raw}}$（允许全角符号、Unicode 组合变音符、`NFKC` 兼容字符与多字节 Emoji）。
   - 对每个字符构建双向精确映射表 $\pi: i_{\text{norm}} \mapsto [s_i, e_i)$，确保任何规范化 Token 与浓度片段回切原始字符串 $Q_{\text{raw}}[s:e]$ 逐字还原。
   - 浓度单位统一换算为 `% w/w`：`1 ppm = 0.0001%`，`1 mg/kg = 0.0001%`。
2. **等价类合并契约（`alias_equiv_solver`）**：
   - 使用并查集（Union-Find）+ 路径压缩维护俗名、商品名、标准中文名、标准 INCI 与 CAS 编号的等价关系。
   - 代表元选取仅依赖确定性优先级元组 `(tier_rank, canonical_name)`，与边输入顺序完全无关；若同一等价类桥接两个互异 CAS 编号，抛出或记录 `ALIAS_CAS_CONFLICT` 诊断码。
3. **版本切流与乐观锁契约（`canary_lexicon_ctrl` & `banlist_vocab_store`）**：
   - 词典版本状态机：`DRAFT -> CANARY -> ACTIVE -> RETIRED | ROLLED_BACK`。
   - 每次写入/激活/晋升均校验 `expected_version == current_version`，过期提交拒绝并抛出 `StaleEditionError`。
   - 分流哈希使用 FNV-1a 确定性映射至 `[0, 10000)` 基点（bps），灰度规则由 `canary_lexicon_ctrl` 原子生效后写入 SQLite WAL `lexicon_versions`，再由 `banlist_vocab_store` 验证 SHA-256 快照摘要。
4. **规则优先级裁决契约（`restricted_dose_guard`）**：
   - 当同一成分或协同组命中多条禁限规则时，统一按全序优先级键 `(applicable_exemption, severity, scope_specificity, inapplicable_exemption, regulatory_priority, rule_id)` 升序裁决主结论，并保留全部命中规则形成冲突明细表。
   - **禁用不被剂型限用压低**：在缺少适用豁免时，`PROHIBITED`（禁用）在任意剂型下都不能被 `RESTRICTED`/`CONDITIONAL_ALLOWED` 条款降低权重；严重度 `severity` 优先于剂型专属度 `scope_specificity`，禁止把禁用改写排入候选池。
   - **豁免显式化**：仅当条款携带非空 `exemption_scope` 且覆盖当前评估剂型（`ALL` 或等于当前剂型）时，才构成对全局禁令的合法剂型特例；豁免仅在其覆盖剂型生效，未覆盖剂型禁令照常阻断。
   - 冲突由 `banlist_vocab_store.rule_conflict` 统一检测并分级：`BLOCKER`（无豁免的剂型/放行条款压低禁用）、`MAJOR`（无豁免的跨等级冲突）、`MINOR`（同剂型桶同等级限额不一致）；裁决状态枚举：`BLOCKED`（禁用）、`DOSAGE_EXCEEDED`（超限）、`WARN_NEAR_LIMIT`（接近上限 ≥85%）、`PASS`（合规放行）。
   - 词典比对按原料（INCI/CAS）与剂型（`product_scope`）双键区分，等级升降（`TierGradeChange`）与分剂型限额变动（`ScopeLimitChange`）分别报告，不得相互混淆。
5. **发布门禁契约（`canary_lexicon_ctrl`）**：
   - 激活（`CANARY`）或全量晋升（`ACTIVE`）前，从 WAL 重新加载该版本全部规则并运行与守卫相同的冲突检测器；存在 `BLOCKER`/`MAJOR` 级冲突时抛出 `ReleaseGateError`（原因码 `RULE_CONFLICT_RELEASE_BLOCKED`），拒绝切换且不产生任何部分状态变更（不得全量切换）。
   - 审查（守卫裁决）、排序（候选池掩码）与回执（审计核验单）共用同一份 `RuleConflict` 明细与 `release_blocked` 标志，保证三处对账一致并标明冲突级别。
   - 提供只读审查入口 `inspect_rule_conflicts`（始终返回分级明细、不抛异常）与强制门禁入口 `evaluate_release_gate`；紧急回滚可显式 `enforce_release_gate=False` 旁路。
6. **数值稳定与束搜索契约（`formula_query_ranker`）**：
   - 路径概率归一化采用最大值平移 `LogSumExp`：
     $$\text{LSE}(x) = m + \log\sum_i \exp(x_i - m), \quad m = \max_i x_i$$
     确保在极端对数分值 $\pm 500$ 下无 `NaN`/`Inf` 且与 `Decimal` 高精度参考实现误差 $< 10^{-6}$。
   - 束搜索打分采用长度归一化得分 $\frac{\sum \log p_t}{(L)^\alpha}$，内置 2-gram 重复阻断与合法节点状态机转移掩码（禁止 `PROHIBITED` 成分直接进入 `ALLOWED_REWRITE`）；排序服务另以守卫 `blocked_ingredients` 做硬掩码并对解码结果做泄漏断言，禁用改写在任意剂型下不得进入候选池。
   - 改写缓存键为 `(query_norm, product_type, edition_digest, policy_hash, algo_version)`；上游词典切流或参数变化自动失效旧缓存。
   - 离线评估支持空正样本查询（返回 `EMPTY_POSITIVES` 标记而不除零）。
7. **对账与不变量（`inci_audit_vault`）**：
   - 核验单记录 `edition_id`、`edition_digest`、`cache_status`、`block_ticket` 与 `rewrite_graph` 的 SHA-256 载荷摘要，支持按版本全量对账。
   - 核验单持久化 `conflict_level`、`release_blocked` 与 `rule_conflicts` 明细，确保与守卫票据、排序掩码所见冲突集合逐字一致。

## 2. 退化样本原因码表

| 原因码 | 触发模块 | 语义 |
|---|---|---|
| `EMPTY_QUERY` | `inci_span_parser` | 空字符串或纯空白/控制符查询 |
| `OFFSET_DEGENERATE` | `inci_span_parser` | 规范化后字符区间长度异常 |
| `INVALID_CONCENTRATION` | `inci_span_parser` | 负浓度或超过 100% w/w 浓度 |
| `ALIAS_CAS_CONFLICT` | `alias_equiv_solver` | 同等价类出现两个冲突 CAS 主键 |
| `UNRESOLVED_ALIAS` | `alias_equiv_solver` | 未命中词表且低于模糊匹配阈值 |
| `STALE_EDITION_CONFLICT` | `canary_lexicon_ctrl` | 乐观锁版本号不匹配 |
| `RULE_CONFLICT_RELEASE_BLOCKED` | `canary_lexicon_ctrl` | 版本含 BLOCKER/MAJOR 级矛盾条款，发布门禁阻断切换 |
| `PROHIBITION_WEIGHT_LOWERED_WITHOUT_EXEMPTION` | `banlist_vocab_store` / `restricted_dose_guard` | 无适用豁免的剂型条款压低全局禁用（BLOCKER） |
| `TIER_CONFLICT_WITHOUT_EXEMPTION` | `banlist_vocab_store` / `restricted_dose_guard` | 同剂型无豁免的跨等级冲突（MAJOR） |
| `DIVERGENT_LIMIT_SAME_TIER` | `banlist_vocab_store` / `restricted_dose_guard` | 同剂型桶同等级限额不一致（MINOR） |
| `PROHIBITED_INGREDIENT` | `restricted_dose_guard` | 命中高危禁添原料清单 |
| `DOSAGE_LIMIT_EXCEEDED` | `restricted_dose_guard` | 单成分或协同组总浓度超上限 |
| `CACHE_INVALIDATED` | `formula_query_ranker` | 词典版本或策略指纹变更触发重算 |
| `EMPTY_POSITIVES` | `formula_query_ranker` | 评测样本无相关正例，安全跳过除零 |
