# 2026-10 体检 + P0-2/P0-3 开发日志

依据：`docs/QUANTDINGER_RESEARCH_2026-10.html` 研究后的对照体检。原则是「最小根因修复」，每项都配有回归测试（`tests/test_audit_2026_10.py`）。

## 一、体检计划（8 个维度）

| # | 维度 | 检查点 |
|---|------|--------|
| A | 风控执行链 | 硬止损 / 减仓是否会被投委会、自动执行或去重挡住 |
| B | 学习闭环标签 | 投票结算的方向、弃权、跨市场串结 |
| C | 复盘归因 | 基准 ticker、买卖配对、基准数据缺口 |
| D | VIP 建议复盘 | 判定对称性、队列饥饿 |
| E | 数据源 | 配额耗尽后的行为、财报 PIT（公告日） |
| F | 统计评估 | 自助法独立同分布假设、多重比较、成本敏感性 |
| G | LLM 可追溯 | 理由能否回查到输入数据 |
| H | 并发 / 门禁 | 执行单竞态、质量门、调参留出集 |

## 二、发现与处置

| # | 问题 | 严重度 | 处置 |
|---|------|--------|------|
| 1 | 投委会否决会挡掉硬止损和减仓卖单 | 高 | 已修：`_is_risk_reducing` 实现非对称否决，减险计划不受否决，保留待确认；质询改票后重新 gating 时同样处理 |
| 2 | 投票结算不分方向，reject 票在赢单上被记为「对」，abstain 也被结算 | 高 | 已修：按方向标注，approve 族盈利记对，reject 族亏损记对，abstain 作废（`is_correct=-2`，不计入准确率和校准）；结算按 prediction_value 和 market 过滤 |
| 3 | 复盘基准写死为 000300.SH / SPY，且 ^GSPC、^HSI 无快照 | 中 | 已修：基准改用 `default_benchmark_ticker(market)`；价格更新时，基准缺数据会用代理 ETF（SPY / 2800.HK）回填 |
| 4 | 卖单与卖出时刻之后的买单配对 | 中 | 已修：trade_reviewer 和 preference_learner 只与 `created_at <= sell` 的买单配对 |
| 5 | VIP 建议长期无价格，永远 pending 堵住队列；「关注」涨了也算对 | 中 | 已修：未知动作立即作废，无价格超过 60 天作废；「关注」改为对称判定 `abs(chg) <= band` |
| 6 | 已有挂单的标的，硬止损巡检会再生成一张重复卖单；auto_execute 会丢弃硬止损单 | 中 | 已修：巡检跳过已有 pending 或挂单 sell 的票；auto_execute 无条件保留硬止损单 |
| 7 | Tushare 配额耗尽后同日继续狂刷 | 中 | 已修：配额类报错会闩锁到北京次日 0 点 |
| 8 | Tushare 快报 report_date 取期末日而非公告日，存在前视风险 | 中 | 已修：优先使用 ann_date，fiscal_quarter 由 end_date 推导 |
| 9 | 质量门黄灯不降低置信度 | 低 | 未做，详见第四节 |
| 10 | bootstrap 采用独立同分布重采样，低估收益序列自相关下的区间宽度 | 中 | 已修：新增 `block_bootstrap_ci`（移动块） |
| 11 | 从多个配置中挑最优时缺多重比较校正 | 高 | P0-2 已做，见第三节 |
| 12 | LLM 理由无法回查到输入数据 | 高 | P0-3 已做，见第三节 |

## 三、改进项

### P0-2：PBO / DSR / 成本压测（`watchlist/evaluation.py`、`event_backtest.py`）
- `pbo_cscv(perf T×N, n_splits=16)`：CSCV 过拟合概率，λ=ln(ω/(1−ω))，PBO=P(λ≤0)。
- `deflated_sharpe(returns, trial_sharpes)`：SR₀ 取试验间方差，N 为全部试过的配置数，σ̂ 含偏度和峰度校正。
- `overfit_flags`：PBO>0.5 或 DSR<0.9 时标「疑似过拟合」，只做标记，不自动采纳。
- `incremental_ablation` 结果新增 `selection` 字段，包含最优臂的 DSR，窗口数 ≥8 时附 PBO。
- `run_event_backtest(cost_mult=)` 和 `cost_stress()` 分别在成本 ×1 / 1.5 / 2 / 3 下各回放一次。

### P0-3：证据 ID（`watchlist/evidence.py`）
- `evidence_id = sha256(ticker|metric|as_of|value)[:12]`，同一事实恒得同一 ID。
- 证据来源：L3 观察池行情（close / change_pct / rsi_14 / sma_50 / volume）；L4 在场标的行情和持仓；投委会估值和行情。prompt 末尾附「证据索引」，并硬性要求输出 `evidence_ids`。
- 校验：Pydantic `Citation` 只保留本次索引中真实存在的 ID，编造或串票的 ID 写入 `evidence_invalid_ids`，无有效引用时标 `evidence_label="无据"`。
- 后果：L3 / L4 只标记，不拦截。投委会**赞成票**无据时按弃权计，不计入通过票，摘要会注明张数。反对票不设门槛，与减险不受阻的原则一致。证据索引为空时不判，结构上不误伤。
- 投委会阶段快照中保存 `evidence_index` 原文，复盘时可回查。

## 四、刻意未做 / 已知上限
- Gangtise 配额闩锁：共 46 个响应解析点，且生产环境无凭据，等接入后再统一做。
- 质量门黄灯降低置信度：低优先级，pre_l4 红灯已能拦截。
- 执行单竞态没有唯一约束：现有 pending 去重已覆盖常见路径，需要时再加 DB 唯一索引。
- 调参没有留出集：已有 overfit_flags 标记，且不自动采纳，风险可控。
- signal_calibration / pit_gate 尚未接入主链路，单独立项。
- 投票结算以交易盈亏为近似（ponytail 注释已标注），升级路径是固定持有期对基准超额结算。

## 五、验证
- `tests/test_audit_2026_10.py`：11 项。
- 定向用例：auto_execute / committee / decision / snapshot 共 70 项；advice / accuracy / vote 共 139 项；evaluation / ablation / backtest 共 48 项。
- 全量串行 pytest：2602 passed / 5 skipped；唯一失败 test_price_update_filters_by_market 为代理 ETF 回填引起的预期行为变化，已更新断言（7 passed）。

---

# 追加：A股仓位长期偏低（2026-10-20）

## 现场
A股决策账户总资产 469.7 万，持仓 12.6 万（2.69%），L2 目标权益 36%（约 169 万）；近 40 天已实现 -30.65 万。
美股同口径持仓 20.8%。根因是「扩张通道窄 + 买入被系统性否决 + 名单抖动」三者叠加。

## 逐项改动与验收

| 项 | 改动 | 验收 |
|---|---|---|
| P0-1 | `_plan_gap_fills` 纳入 `tactical_holdings`，按 `BH_GAP_TACTICAL_FACTOR`（默认 0.5）打折；水位仍写 L2 原始目标，避免收敛点被压低 | `test_gap_driver.py` 新增 2 项：tactical 进入通道、已达目标不产单 |
| P0-2 | 新增 `_attach_stop_loss`：买入/加仓落库前挂止损，来源 L3 exit_plan → L2 Bear 场景 → 默认幅度（A股 10%、美股 8%）；高于现价则退回默认。硬止损巡检优先读执行计划上的止损 | 新增 4 项：L3 优先、默认幅度/卖单跳过、拒绝高于现价的止损、无 L3 计划时巡检仍触发 |
| P1-1 | `committee_value.md` 增加「估值口径」：成长池按历史分位与同业中位数相对判断，绝对 PE 单独不构成否决；否决须同时满足分位 ≥90% 且同业显著更低 | `test_committee_value_growth_pool.py` 2 项 |
| P1-2 | 新增 `_stabilize_selection`：新进 L2 名单的标的须昨日亦在名单才纳入（存量不受影响、断档日不启用），清仓因此天然延后一天 | `test_l2_selection_stability.py` 5 项 |
| P2-1 | `apply_committee_modifications` 遇「原股数 >0、投委会缩到 0」直接置 `rejected`（`[投委会取消]`），不再留下 0 股单空转 | `test_review_fixes.py` 新增 2 项 |
| P2-2 | `create_tactical_plan` 先取消同 ticker 同日 active 计划；`get_tactical_plans_by_date` 默认只返回 active（`include_inactive=True` 保留留痕）；巡检用 `ORDER BY plan_date DESC LIMIT 1` 时不再取到空 exit_plan | `test_gap_driver.py` 新增 1 项 |

## 兼容性处理
- `get_tactical_plans_by_date` 新增可选参数，默认行为收紧为 active；阶段快照测试改用 `include_inactive=True` 校验历史留痕。
- 止血：LLM 把 `stop_loss` 写成裸数字/字符串时按价格解析，不因类型异常中断整个 L4 批次。
- 硬止损巡检在止损只来自执行计划（无 L3 计划）时不再因 `plan=None` 崩溃。

## 验证
- 相关模块：180 passed。
- 全量串行 pytest：2619 passed / 5 skipped。

---

# 追加二：A股仓位复核（2026-10-28）

## 上一轮改动的实际效果（生产 10-20 ~ 10-28）

| 项 | 结论 | 证据 |
|---|---|---|
| P0-1 缺口驱动纳入 tactical | ✅ 生效 | 每天稳定产出 4–7 条 `gap_driven` 战术计划 |
| P0-2 买入强制止损 | ✅ 生效 | 10-20 后所有买卖单都带 `stop_loss`，"无止损"否决理由基本消失 |
| P1-1 价值委员成长池口径 | ⚠️ 部分 | 价值委员否决仍占 17/31 |
| P1-2 L2 名单稳定 | ⚠️ 部分 | 10-21~23 名单连续一致；周度刷新后仍换票 |
| P2-1 零股撤销 / P2-2 同日去重 | ✅ 生效 | 无新的 0 股空转与重复战术计划 |

**结果：仓位仅 3.85%**（688582 2.38%、002025 1.33%、688383 0.36%），仍远低于 36% 目标。

## 新发现的三个根因

1. **委员 provider 全部降级到 deepseek**（P1-5）
   qwen/kimi/glm 相继欠费（`model_call_stats`：kimi 10-11 欠费、qwen 10-16 欠费、glm 10-23 欠费），
   四位委员全部落到智能调度 top-1。独立性守卫因此把 **13/26 笔**已批准计划按「交叉验证失效」拦下，
   其中包含 10-27 那笔**四票全票通过（78%）的 688383 止损卖单**。
   拒因只写"独立性不足"，看不出是账号欠费导致的降级。

2. **止损位与 L2 策略口径打架**（P1-3）
   688383 以 92.19 买入、止损 78.0（-15.4%，取自 L2 Bear 场景），而 L2 策略原文写"自成本回撤 7%"；
   002025 同为 -15.3%。等于实际承受的是更松的那套。

3. **决策账户没有每日盯市**（P1-4）
   只有 VIP 账户在 `job_vip_project` 里重估；决策中心 sim 持仓的 market_value 停在 10-23，
   而 10-27 的最新收盘已让三只持仓再跌 3–6%。L2 缺口与 L4 定股一直在用旧市值算仓位。

## 本轮改动

| 项 | 改动 | 验收 |
|---|---|---|
| P1-3 | `_attach_stop_loss` 增加单笔亏损上限：候选止损比"现价×(1−上限)"更松时收紧，并记 `capped_from`（A股 10%、美股 8%） | `test_gap_driver.py` 新增 2 项（收紧 / 不放宽） |
| P1-4 | 新增 `_remark_decision_positions`，在 `job_price_update` 之后按最新收盘价重估各用户决策账户持仓与权益 | `test_decision_remark.py` 2 项 |
| P1-5 | `_build_llm_chain` 改为**先按委员指定 provider 取**，失效才回落角色配置/调度；独立性拦截的拒因追加各指定 provider 的禁用状态 | `test_committee_provider_diversity.py` 4 项 |

## 需要人工处理（代码无法代劳）

- **qwen / kimi / glm 三家的余额**：在 AI 配置中心充值后「测试并恢复」，四委员才能恢复异家交叉验证。
  在此之前 P1-5 只能保证"指定 provider 健在时优先用它"，不能凭空变出额度。

---

# 追加三：决策运行台账（2026-10-29）

## 背景
qwen / kimi / glm 已充值并在生产确认恢复（`provider_gate.disabled_info` 三家均返回 None；
openrouter 仍是模型级 404，与欠费无关）。多模型交叉验证恢复后，需要一条**跨层、跨日**的
主线来回答「这一轮决策一个周期后到底怎么样」——现有表都是按单票（sim_trades、
execution_plans）或按单层（layer_performance、committee_reviews）存。

## 新增
- **表 `decision_runs`**：每轮 L1→L4+投委会 一行，记录
  - 输入：`l1_id` / `l2_id` / `l2_equity_pct` / 决策前实际 `equity_pct_before`
  - 产出：L3/L4 条数、投委会通过/否决/独立性拦截数、当日成交数
  - 参与模型：`provider_count` / `providers`（用于核对交叉验证是否真的"交叉"）
  - 事后：`outcome_due_date`（T+5）、`outcome_status`、`equity_pct_after`、`equity_change_pct`
- **写入**：`record_decision_run()`，挂在 `run_daily_decision` 与 `run_full_refresh` 的两处
  `*_done` 之前；失败只告警，不影响决策本身。
- **回填**：`settle_decision_runs()` + 每日定时任务 `decision_run_settle`（双市场、多用户），
  到期记录按当前权益占比结算，并把变化写成 `notes`。
- **查询**：`GET /api/decision/runs`（列表，支持 market / limit / outcome_status）、
  `GET /api/decision/runs/{run_id}`（单条，按用户与市场隔离）。

## 为什么主指标是「权益占比变化」而不是收益率
本项目长期的问题是**仓位到不了目标**（2026-10 前长期 2.7%~3.9% vs 目标 36%）。
按单票收益率复盘会被个别票的运气带偏；权益占比变化直接回答「这一轮方法论有没有把组合带到
目标附近」，与 L2 的 `equity_pct` 同一口径，可跨周比较。

## 验收
- `tests/test_decision_runs.py`：6 项（写入/读取、列表过滤、到期判定、结算回填、上下文采集）。
- 全量串行 pytest：2632 passed / 6 skipped（另修掉一条既有测试的写死日期：
  `test_financial_data` 的研报日期用固定 2026-05-01，随时间掉出「近 6 月」窗口，改为相对日期）。

---

# 追加四：easy_tdx 研究报告落地（2026-11-12）

依据 `docs/EASY_TDX_RESEARCH_2026-11.html` 的 P0/P1 建议，按优先级实现。

## P0 — 统一费率模型（`watchlist/fees.py`）

**病史**：费率三处各写各的——实盘模拟 `COMMISSION_RATE=0.001` 双边且**无印花税**；
`event_backtest.COST_CONFIG` 佣金 2.5bp + 卖方印花税 5bp（合理）但**无生产调用方**；
权益曲线又按 0.1% 反推现金。`sim_trades.commission` 列恒为 0（建仓函数根本没这个参数）。

**改动**：
- 新增 `fees.py`：按证券代码前缀判品种（股票/ETF/可转债/B股/指数/美股），
  印花税只对股票卖方收取（ETF、可转债法定免征），佣金取保守默认、支持最低佣金。
- `trade_executor` 买卖两侧改用 `resolve_fee_model`，并把 `commission` 真正写进 `sim_trades`
  （`create_sim_trade` 新增参数，此前该列恒为 0）。
- `event_backtest._commission` 接同一份费率，保留 4 位小数精度（逐笔到分会让多笔回测系统性偏差）；
  `COST_CONFIG` 改为从 fees 推导，避免两套数字各自演化。
- `trading_api` 的权益曲线：已成交流水直接采信存储的 commission，历史行才回退到按品种重算——
  用今天的费率重算旧成交会让曲线与账户现金对不上。

## P1 — 未收盘 bar 语义

`market_snapshots` 新增 `bar_status`（completed/provisional）。A股当日 15:05 前写入的 bar
自动标 provisional；`get_latest_snapshot` / `get_snapshots` **默认只返回 completed**，
`include_provisional=True` 才可见。历史 bar 与美股一律 completed（美股收盘在北京凌晨，窗口跨日，
收益不抵复杂度）。修的是"盘中价被当成收盘价喂给 L2 缺口、L4 定股、硬止损巡检"这一类偏差。

## P1 — 数据源健康分

`scheduler` 新增进程级健康分（借鉴 easy_tdx `_health.py`）：失败 ×0.5、成功 +0.2、连续 3 次失败
冷却 120 秒。`order()` 的排序键从 `recent_load` 改为 `recent_load / score`，并剔除冷却中的源。
DataHub 在成功/空返回/异常三处分别记账——空返回不算熔断（可能确实无此标的），但会衰减分数，
让它慢慢沉底而不是每轮都被优先选中再空转。与既有的额度闩锁（`is_over_quota`）正交。

## P1 — 消融跨窗语义

`summarize_oos` 增加 `windows_are_independent` 显式声明，默认在返回值里置
`assumption_unverified=True`：每个窗口必须空仓起步、窗口结束强制平仓，否则跨窗持仓会被
"期初买入期末卖出"重复计一次（easy_tdx 记录过组合收益虚增 +126% vs 真实 +13%）。
本函数只做聚合、无从判断调用方是否遵守，因此把它变成报告里可见的前提声明而不是隐含假设。

## 验收
- 新增测试：`test_fees.py`(5)、`test_bar_status.py`(5)、`test_scheduler.py::TestSourceHealth`(4)、
  `test_event_backtest` 新增 ETF 免印花税 1 项。
- 受影响的既有断言已按新口径更新（回测佣金万 2.5→万 3、美股零佣、股票最低佣金 5 元）。
- 全量串行 pytest：2690 passed / 6 skipped。

---

# 追加五：生产日志复核与修复（2026-11-14）

## 复核发现
- A股仓位 7.17%（L2 目标 36%），美股 25.1%（目标 38%）
- 11-04 起每天两市完成 L1→L4+投委会；四家 provider 已恢复，独立性拦截降到 1 次
- 付费流量：陈旧兜底任务每 6h 为每票调 2 次 LLM，两天烧掉 55 次×2

## 修复
| 项 | 问题 | 修法 |
|---|---|---|
| P0-1 | 挂单按 fetched_at 36h 判过期，周末必然超期 → 永不撮合 | 新增 data_freshness.bar_age_trading_days，按交易日判定 |
| P0-2 | 台账 committee_* 恒为 0 | 改按本轮时间窗查 committee_consensus |
| P1-2 | L2 目标权益单日跳 16pct | 加单轮 10pct 上限，现金同步调整 |
| P1-4 | 同日多条 run 重复结算 | 同市场同到期日共用一次快照并注明 |
| 省流 | 情报/策略重复调用 LLM | 内容指纹一致即跳过；aggregate_fingerprint / input_fingerprint |
| 省流 | minimax 等落 openai 兜底价 | 补 COST_TABLE 条目 |

## 验收
- 新增 test_freshness_and_cost.py 11 项
- 全量 2702 passed / 5 skipped

---

# 追加六：最新一轮决策复核与修复（2026-11-15）

## 上轮修复的效果（11-13 → 11-15）
- A股持仓 7.17% → 8.72%，市值 33.2 万 → 40.3 万；美股 22.14% → 31.78%
- 台账投委会统计恢复（A股 4 次/通过 3，美股 3 次/通过 3）；独立性拦截 0 次
- LLM 调用 106 次/日 → 43 次/日（指纹跳过生效）
- 佣金落库生效（16.03 / 5.77）

## 本轮发现并修复
| 问题 | 根因 | 修法 |
|---|---|---|
| 周日凌晨 A股自动成交 | auto_execute_pending 无开市判断，按当时快照价成交 | 闭市时保留 pending，开市后再处理 |
| 11 笔 7~9 月僵尸 pending 清不掉 | 收尸任务走 _iter_users，会按「必须有可用 LLM」过滤掉被冻结用户——恰是其旧单烂在库里 | 改按库里实际有 pending 的用户集合遍历 |
| 行情停在上一交易日仍出买入单 | 无交易日级别的新鲜度拦截 | L3 标记陈旧标的，L4 跳过其 buy/add（卖出不受限） |

注：A股 cn_price_* 心跳停在 11-13 是周末，非故障。

## 验收
- 全量 2703 passed / 5 skipped；同步修正 18 项因新闸门而失效的既有测试

---

# 追加七：11-16 决策复核（早盘数据缺陷 + 止损被挂单遮挡）

## 上轮修复的效果（11-13 → 11-15 → 11-16）
- A股权益占比 7.17% → 8.72% → **10.15%**（市值 33.2万 → 40.3万 → 46.7万，持仓 8 → 9 只）
- 美股 22.14% → 31.78%
- 台账投委会统计 0/0 → 4 次·通过 3 / 3 次·通过 3；独立性拦截 0
- 7~9 月 11 笔僵尸 pending 全部清空（收尸任务的用户集合修复生效）
- 闭市不成交生效：11-15 凌晨那两笔是周日生成的，按今天的闸门会被保留到开市
- 付费流量：11-15 全天 43 次，11-16 至 18:30 共 39 次

## 本轮发现的两个新问题

### 问题一：拿到 bar ≠ 拿到最近的 bar（假成功）
16:00 盘后抓价，东财系（efinance/akshare）当日被限流。日志 22 次 `RemoteDisconnected`，
熔断 60s 后重试又被打回，反复循环。兜底源 baostock 接住了，但**它的当日 EOD 要到 18:00 后才有**，
于是返回的最后一根是 11-13。`_fetch_one` 只看「有没有数据」就返回 `ok` →
`price` 心跳记「27/27 success」、oplog 写「成功 27」——**当日 bar 实际只落了 4/28**。
次日 18:30 的决策会拿 11-13 的价算仓位，再被「陈旧不生成买入」拦掉，形成「看起来成功、实则空转」。

修法：`_fetch_one` 收尾用 `bar_age_trading_days(最后一根 bar, market) > 0` 判 `stale`；
`job_price_update` 把 `stale` 计入 fail 维度，`last_error` 写明「N 只行情停在上一交易日」。
判据按交易日，周末不会误报（周六抓周五的 bar 就是最新）。

### 问题二：等涨挂单把硬止损挡住了
挂单限价卖单的成交条件是「现价 ≥ 挂单价」。11-15 生成的 `300938.SZ` 卖 1400 股挂单价 22.5，
今天收 20.45——**这张单永远不会成交**。而硬止损巡检的去重集合只看「有没有在途卖单」，
于是该票的止损位 20.95 早已跌破，巡检每轮都跳过，仓位一直裸奔到挂单 14 天到期。
这与「减险不设门槛」的原则直接冲突：一笔等反弹的单把真正的风控挡在了外面。

修法：去重判据改为「这张在途卖单在当前价下确实会成交」才算已覆盖——
市价单（无挂单价）算覆盖；有挂单价且现价 ≥ 挂单价算覆盖；现价低于挂单价的等涨单不算。
读不到价格时按已覆盖处理（宁可少发一张卖单，不重复抛售同一仓位）。

## 现场遗留（非代码问题）
- baostock 兜底慢：进程级全局锁 + 每票 login/logout，28 只串行约 84s，而 `_fetch_one` 超时 25s，
  越靠后的票越必然被丢弃 → 已手工补抓，32/33 有当日 bar（余 000300 由基准任务单独深抓）。
  真正的修法是把 baostock 会话做成复用的单次 login + 批量查询，改动面较大，另立项。
- 688376 当天早上以 50.24 买入、当天跌破止损 48.9：该买入计划 11-11 生成，压到 11-16 开盘执行时
  价格已偏离 L4 假设。止损机制本身工作正常，暴露的是「计划生成到执行之间的时效」问题。

## 验收
- 新增：`test_price_pipeline.py::TestStaleBarTreatedAsNotOk`（2 项）、
  `test_decision_discipline.py::TestRestingSellDoesNotMaskHardStop`（3 项，含 1 项反向保护）
- 相关模块 94 passed
- 全量串行 pytest：2708 passed / 5 skipped（483s）

---

# 追加八：11-25 复核（一周零成交 + 减险被独立性闸拒掉）

## 上一轮（11-16）的效果与失效点

| 指标 | 11-16 | 11-25 | 结论 |
|---|---|---|---|
| A股权益占比 | 10.15% | 13.03% | 仓位确有抬升 |
| A股持仓 | 9 只 / 46.7万 | 10 只 / 60.0万 | 数量、金额都增 |
| A股总权益 | 459.9万 | 460.1万 | 基本走平（初值 500 万） |
| 11-17 起成交笔数 | — | **2 笔** | 七个交易日近乎停摆 |
| 台账 executed_count | 0 | 0（每天） | 自动执行实际没跑成 |
| 投委会独立性拦截 | 0 | **9 / 7 次** | 回到 10 月形态 |

## 三个叠加的根因

### 一、决策在闭市跑 + 没有开市补执行 → pending 永不成交（P0）
决策任务固定在 18:30（A股）/ 19:30（美股）北京时间，两市此刻都已闭市。11-16 加的
「闭市不成交」守卫正确地把计划全部保留为 pending —— 但**没有任何任务在开市后把它们推出去**。
`resting_limit_poll` 只处理「挂单」（confirmed + resting_until），不管 pending。
结果：11-17~11-24 七个交易日只有 2 笔成交，且都是 11-17 之前的挂单被撮合。
台账 `executed_count` 每天都是 0，正是这一现象的直接记录。

修法：把「补执行 pending」挂进已有的 hourly 挂单轮询（它本来就有开市判断），
开市时段对每个开自动执行的用户把 pending 推完。不改决策时间表，不新增任务。

### 二、独立性守卫把减险卖单也拒了（P0）
`committee.py` 原条件：
```python
if _is_risk_reducing(exec_plan) and verdict_raw != "approved" and (
    verdict_raw != "approved_with_modifications" or independence_blocked):
```
在「裁决 approved + 独立性失效」时，第一项 `verdict != approved` 为假 → 整支跳过 →
直落 `elif independence_blocked and verdict in (approved, ...)` → **reject**。
减险豁免只覆盖了「被否决」的情形，没覆盖「通过但交叉验证不可信」的情形。

生产实证：11-17~11-24 A股 13 笔计划里 8 笔因独立性被拒，其中 7 笔是卖出
（002025、300938、603005、688018、300672、002008、600580）。这些持仓随后继续下跌：
300938 -21.71%、300672 -18.32%、002025 -12.88%、600580 -12.08%。

修法：条件改为 `risk_reducing and (verdict != "approved" or independence_blocked)`，
减险在任何裁决组合下都保留待确认；加风险的买入仍照旧被拒。

### 三、provider 再次降级（外部）
近 7 天：kimi `余额欠费`、glm `余额欠费`、qwen `请求超时`、minimax `请求超时`。
四位委员因此挤到 deepseek（偶尔加 xiaomimimo），触发独立性守卫。
deepseek 774 次 0 失败，是唯一稳定的来源。**需在 AI 配置中心充值 kimi / glm**；
qwen / minimax 的超时是服务端问题，可观察。

## 现场数据（11-25）
- A股 10 只持仓，成本 62.73 万 / 市值 59.97 万，未实现 -2.76 万（-4.4%）
- 盈利 2 只（688981 +8.06%、688018 +5.15%），亏损 8 只
- 近 7 日已实现盈亏 0（无卖出成交）
- 仍 pending：300604.SZ 卖出 100 股（11-16 生成，硬止损，已连续 8 天 approved 但从未成交）、
  AMAT 卖出 30 股（11-18）

## 验收
- 新增：`test_committee_quorum_freshness.py` 2 项（减险豁免 + 买入仍拒）、
  `test_scheduler.py` 2 项（开市补执行 / 闭市不补执行）
- 相关模块 100 passed
- 全量串行 pytest：2711 passed / 6 skipped（627s）
