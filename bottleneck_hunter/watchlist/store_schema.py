"""WatchlistStore 的表结构 / 索引 / 迁移 DDL。

从 store.py 抽出，纯 SQL 常量，无逻辑。由 store.py 的 _init_db 执行。
"""

from __future__ import annotations

CREATE_TABLES = """
-- ponytail: 未上线研究表不做旧开发版迁移；旧表须备份后单独重建，不能靠 IF NOT EXISTS 升级。
CREATE TABLE IF NOT EXISTS research_snapshots (
    snapshot_id TEXT NOT NULL,
    user_id TEXT NOT NULL CHECK(length(trim(user_id)) > 0),
    market TEXT NOT NULL CHECK(length(trim(market)) > 0),
    strategy_version TEXT NOT NULL,
    as_of TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(user_id, market, snapshot_id)
);

CREATE TABLE IF NOT EXISTS research_observations (
    observation_id TEXT NOT NULL,
    user_id TEXT NOT NULL CHECK(length(trim(user_id)) > 0),
    market TEXT NOT NULL CHECK(length(trim(market)) > 0),
    metric TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    PRIMARY KEY(user_id, market, observation_id)
);

-- 来源关联由封存 INSERT 自动生成；独立触发器在 foreign_keys=OFF 时也校验引用。
CREATE TABLE IF NOT EXISTS research_snapshot_observations (
    user_id TEXT NOT NULL,
    market TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    observation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    PRIMARY KEY(user_id, market, snapshot_id, observation_id),
    UNIQUE(user_id, market, snapshot_id, ordinal),
    FOREIGN KEY(user_id, market, snapshot_id) REFERENCES research_snapshots(user_id, market, snapshot_id),
    FOREIGN KEY(user_id, market, observation_id) REFERENCES research_observations(user_id, market, observation_id)
);

CREATE TRIGGER IF NOT EXISTS research_snapshots_no_replace
BEFORE INSERT ON research_snapshots
WHEN EXISTS (SELECT 1 FROM research_snapshots WHERE user_id=NEW.user_id
    AND market=NEW.market AND snapshot_id=NEW.snapshot_id)
BEGIN SELECT RAISE(ABORT, 'research snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS research_observations_no_replace
BEFORE INSERT ON research_observations
WHEN EXISTS (SELECT 1 FROM research_observations WHERE user_id=NEW.user_id
    AND market=NEW.market AND observation_id=NEW.observation_id)
BEGIN SELECT RAISE(ABORT, 'research observations are immutable'); END;

CREATE TRIGGER IF NOT EXISTS research_snapshot_members_insert
AFTER INSERT ON research_snapshots BEGIN
    INSERT INTO research_snapshot_observations(user_id,market,snapshot_id,observation_id,ordinal)
    SELECT NEW.user_id,NEW.market,NEW.snapshot_id,json_extract(value,'$.observation_id'),key
    FROM json_each(NEW.payload_json,'$.observations');
END;
CREATE TRIGGER IF NOT EXISTS research_snapshot_members_check
BEFORE INSERT ON research_snapshot_observations BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM research_snapshots s
        JOIN json_each(s.payload_json,'$.observations') j ON j.key=NEW.ordinal
        JOIN research_observations o ON o.user_id=s.user_id AND o.market=s.market
            AND o.observation_id=NEW.observation_id AND json(o.payload_json)=json(j.value)
        WHERE s.user_id=NEW.user_id AND s.market=NEW.market AND s.snapshot_id=NEW.snapshot_id
            AND json_extract(j.value,'$.observation_id')=NEW.observation_id
    ) OR EXISTS (
        SELECT 1 FROM research_snapshot_observations WHERE user_id=NEW.user_id AND market=NEW.market
            AND snapshot_id=NEW.snapshot_id AND (ordinal=NEW.ordinal OR observation_id=NEW.observation_id)
    ) THEN RAISE(ABORT, 'research snapshot membership is immutable or invalid') END;
END;
CREATE TRIGGER IF NOT EXISTS research_snapshot_members_no_update
BEFORE UPDATE ON research_snapshot_observations
BEGIN SELECT RAISE(ABORT, 'research snapshot membership is immutable'); END;
CREATE TRIGGER IF NOT EXISTS research_snapshot_members_no_delete
BEFORE DELETE ON research_snapshot_observations
BEGIN SELECT RAISE(ABORT, 'research snapshot membership is immutable'); END;

CREATE TRIGGER IF NOT EXISTS research_snapshots_immutable
BEFORE UPDATE ON research_snapshots BEGIN SELECT RAISE(ABORT, 'research snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS research_snapshots_no_delete
BEFORE DELETE ON research_snapshots BEGIN SELECT RAISE(ABORT, 'research snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS research_observations_immutable
BEFORE UPDATE ON research_observations BEGIN SELECT RAISE(ABORT, 'research observations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS research_observations_no_delete
BEFORE DELETE ON research_observations BEGIN SELECT RAISE(ABORT, 'research observations are immutable'); END;
CREATE TABLE IF NOT EXISTS watchlist (
    id              TEXT PRIMARY KEY,
    ticker          TEXT NOT NULL,
    company_name    TEXT NOT NULL,
    company_name_cn TEXT DEFAULT '',
    market          TEXT DEFAULT 'us_stock',
    tier            TEXT NOT NULL CHECK(tier IN ('focus','normal','track')),
    tier_rank       INTEGER DEFAULT 0,
    composite_score REAL DEFAULT 0.0,
    source          TEXT DEFAULT 'manual',
    source_analysis_id TEXT,
    sector          TEXT DEFAULT '',
    bottleneck_node TEXT DEFAULT '',
    added_at        TEXT NOT NULL,
    updated_at      TEXT,
    notes           TEXT DEFAULT '',
    is_active       INTEGER DEFAULT 1,
    user_id         TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    ticker       TEXT NOT NULL,
    date         TEXT NOT NULL,
    open         REAL,
    high         REAL,
    low          REAL,
    close        REAL,
    volume       INTEGER,
    market_cap   REAL,
    pe_ratio     REAL,
    change_pct   REAL,
    rsi_14       REAL,
    macd         REAL,
    macd_signal  REAL,
    macd_hist    REAL,
    sma_20       REAL,
    sma_50       REAL,
    fetched_at   TEXT,
    market       TEXT DEFAULT 'us_stock',
    UNIQUE(ticker, date)
);

CREATE TABLE IF NOT EXISTS news_digest (
    id            TEXT PRIMARY KEY,
    ticker        TEXT NOT NULL,
    date          TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT DEFAULT '',
    sentiment     TEXT DEFAULT '',
    sentiment_score REAL DEFAULT 0.0,
    source_url    TEXT DEFAULT '',
    source_name   TEXT DEFAULT '',
    llm_analysis  TEXT DEFAULT '',
    fetched_at    TEXT
);

CREATE TABLE IF NOT EXISTS sec_filings (
    id            TEXT PRIMARY KEY,
    ticker        TEXT NOT NULL,
    filing_type   TEXT NOT NULL,
    filed_date    TEXT NOT NULL,
    title         TEXT DEFAULT '',
    summary       TEXT DEFAULT '',
    url           TEXT DEFAULT '',
    is_insider_trade INTEGER DEFAULT 0,
    fetched_at    TEXT
);

CREATE TABLE IF NOT EXISTS insider_trades (
    id            TEXT PRIMARY KEY,
    ticker        TEXT NOT NULL,
    insider_name  TEXT NOT NULL,
    insider_title TEXT DEFAULT '',
    transaction_type TEXT DEFAULT '',
    shares        INTEGER DEFAULT 0,
    price         REAL,
    total_value   REAL,
    date          TEXT NOT NULL,
    source_filing_id TEXT DEFAULT '',
    fetched_at    TEXT
);

CREATE TABLE IF NOT EXISTS options_activity (
    id               TEXT PRIMARY KEY,
    ticker           TEXT NOT NULL,
    date             TEXT NOT NULL,
    unusual_volume   INTEGER DEFAULT 0,
    put_call_ratio   REAL,
    total_call_volume INTEGER DEFAULT 0,
    total_put_volume  INTEGER DEFAULT 0,
    max_oi_strike    REAL,
    max_oi_expiry    TEXT DEFAULT '',
    notable_trades   TEXT DEFAULT '[]',
    fetched_at       TEXT
);

CREATE TABLE IF NOT EXISTS earnings_reports (
    id               TEXT PRIMARY KEY,
    ticker           TEXT NOT NULL,
    report_date      TEXT NOT NULL,
    fiscal_quarter   TEXT DEFAULT '',
    eps_actual       REAL,
    eps_estimate     REAL,
    eps_surprise_pct REAL,
    revenue_actual   REAL,
    revenue_estimate REAL,
    guidance         TEXT DEFAULT '',
    fetched_at       TEXT
);

CREATE TABLE IF NOT EXISTS llm_budget (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    date             TEXT NOT NULL,
    provider         TEXT DEFAULT '',
    model            TEXT DEFAULT '',
    input_tokens     INTEGER DEFAULT 0,
    output_tokens    INTEGER DEFAULT 0,
    estimated_cost_usd REAL DEFAULT 0.0,
    task_type        TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pipeline_status (
    pipeline_name TEXT PRIMARY KEY,
    last_run_at   TEXT,
    last_status   TEXT DEFAULT 'idle',
    last_error    TEXT DEFAULT '',
    next_run_at   TEXT,
    stocks_processed INTEGER DEFAULT 0,
    stocks_total  INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS budget_config (
    key   TEXT NOT NULL,
    value TEXT NOT NULL,
    user_id TEXT DEFAULT '',
    PRIMARY KEY (key, user_id)
);

CREATE TABLE IF NOT EXISTS uzi_analyses (
    id            TEXT PRIMARY KEY,
    entry_id      TEXT NOT NULL,
    ticker        TEXT NOT NULL,
    analysis_type TEXT NOT NULL,
    status        TEXT DEFAULT 'running',
    started_at    TEXT NOT NULL,
    completed_at  TEXT,
    result_json   TEXT,
    summary       TEXT DEFAULT '',
    score         REAL,
    signal        TEXT,
    trap_level    TEXT,
    FOREIGN KEY (entry_id) REFERENCES watchlist(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stock_intelligence (
    id              TEXT PRIMARY KEY,
    entry_id        TEXT NOT NULL,
    ticker          TEXT NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    price_summary   TEXT DEFAULT '{}',
    news_summary    TEXT DEFAULT '{}',
    sec_summary     TEXT DEFAULT '{}',
    options_summary TEXT DEFAULT '{}',
    earnings_summary TEXT DEFAULT '{}',
    source_scorecard_summary TEXT DEFAULT '{}',
    brief_text      TEXT DEFAULT '',
    key_signals     TEXT DEFAULT '[]',
    data_freshness  TEXT DEFAULT '{}',
    status          TEXT DEFAULT 'running' CHECK(status IN ('running','completed','failed')),
    created_at      TEXT NOT NULL,
    completed_at    TEXT,
    error           TEXT DEFAULT '',
    FOREIGN KEY (entry_id) REFERENCES watchlist(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS strategy_records (
    id              TEXT PRIMARY KEY,
    entry_id        TEXT NOT NULL,
    ticker          TEXT NOT NULL,
    intelligence_id TEXT,
    version         INTEGER NOT NULL DEFAULT 1,
    intelligence_summary TEXT DEFAULT '',
    bull_bear_analysis   TEXT DEFAULT '{}',
    core_logic           TEXT DEFAULT '',
    action_strategy      TEXT DEFAULT '{}',
    risk_control         TEXT DEFAULT '{}',
    targets_timeline     TEXT DEFAULT '{}',
    strategy_comparison  TEXT DEFAULT '{}',
    confidence_rating    TEXT DEFAULT '{}',
    signal          TEXT DEFAULT 'neutral' CHECK(signal IN ('bullish','neutral','bearish')),
    confidence      INTEGER DEFAULT 5 CHECK(confidence BETWEEN 1 AND 10),
    reasoning_chain TEXT DEFAULT '',
    status          TEXT DEFAULT 'running' CHECK(status IN ('running','completed','failed')),
    created_at      TEXT NOT NULL,
    completed_at    TEXT,
    error           TEXT DEFAULT '',
    FOREIGN KEY (entry_id) REFERENCES watchlist(id) ON DELETE CASCADE,
    FOREIGN KEY (intelligence_id) REFERENCES stock_intelligence(id)
);

CREATE TABLE IF NOT EXISTS macro_strategies (
    id                  TEXT PRIMARY KEY,
    version             INTEGER NOT NULL DEFAULT 1,
    regime              TEXT DEFAULT 'sideways',
    risk_appetite       TEXT DEFAULT 'balanced',
    recommended_cash_pct REAL DEFAULT 25.0,
    market_summary      TEXT DEFAULT '',
    key_signals         TEXT DEFAULT '[]',
    sector_rotation     TEXT DEFAULT '{}',
    risk_factors        TEXT DEFAULT '[]',
    strategy_text       TEXT DEFAULT '',
    -- N-19 定性：本列**故意不设读取方**。它由 create_macro_strategy 从 result_json 落库，
    -- 但真正送进 L1 日检提示词的是整份 result_json（decision_engine.py `{current_strategy}`
    -- ← json.dumps(result_json)），本列只是同一份数据的平面副本、供排查时直接 SQL 查看。
    -- 别再给它写第二个消费方：那会造成"改了一处、另一处仍陈旧"的分裂。
    valid_until_trigger TEXT DEFAULT '',
    result_json         TEXT DEFAULT '{}',
    status              TEXT DEFAULT 'valid' CHECK(status IN ('valid','needs_minor_tweak','needs_major_revision','superseded')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT,
    -- N-19 定性：**孤儿列**。全仓无写者、无读取方（结构里没有 ADD COLUMN 迁移，但生产
    -- macro_strategies 实测确实带此列 —— 早期建表残留）。保留原样：SQLite 删列要重建整表，
    -- 为零收益在生产库动 macro_strategies 不划算。**切勿**给它接消费方或改成 NOT NULL
    -- —— 它现在永远是 NULL，任何"按到期日过滤"的逻辑都会把所有策略过滤掉。
    expires_at          TEXT
);

CREATE TABLE IF NOT EXISTS strategic_plans (
    id                  TEXT PRIMARY KEY,
    macro_strategy_id   TEXT,
    version             INTEGER NOT NULL DEFAULT 1,
    overall_stance      TEXT DEFAULT 'balanced',
    target_allocation   TEXT DEFAULT '{}',
    sector_targets      TEXT DEFAULT '{}',
    stock_selection     TEXT DEFAULT '{}',
    risk_limits         TEXT DEFAULT '{}',
    rebalancing_triggers TEXT DEFAULT '[]',
    strategy_text       TEXT DEFAULT '',
    result_json         TEXT DEFAULT '{}',
    status              TEXT DEFAULT 'valid' CHECK(status IN ('valid','superseded','invalidated')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS tactical_plans (
    id                  TEXT PRIMARY KEY,
    strategic_plan_id   TEXT,
    entry_id            TEXT,
    ticker              TEXT NOT NULL,
    plan_date           TEXT NOT NULL,
    action              TEXT DEFAULT 'hold',
    entry_plan          TEXT DEFAULT '{}',
    exit_plan           TEXT DEFAULT '{}',
    catalyst_watch      TEXT DEFAULT '[]',
    confidence          INTEGER DEFAULT 5,
    result_json         TEXT DEFAULT '{}',
    status              TEXT DEFAULT 'active' CHECK(status IN ('active','executed','expired','cancelled')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS execution_plans (
    id                  TEXT PRIMARY KEY,
    tactical_plan_id    TEXT,
    entry_id            TEXT,
    ticker              TEXT NOT NULL,
    action              TEXT NOT NULL,
    shares              INTEGER DEFAULT 0,
    target_price        REAL,
    amount              REAL DEFAULT 0,
    method              TEXT DEFAULT 'market',
    priority            INTEGER DEFAULT 5,
    confidence          INTEGER DEFAULT 5,
    reasoning           TEXT DEFAULT '',
    result_json         TEXT DEFAULT '{}',
    status              TEXT DEFAULT 'pending' CHECK(status IN ('pending','confirmed','rejected','executed','expired')),
    rejection_reason    TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    confirmed_at        TEXT,
    executed_at         TEXT
);

-- P2.2 执行状态机审计（docs/DECISION_LOOP_IMPROVEMENT.md）。
-- 为什么必须落表而不是用 SQLite 触发器：触发器拿不到 user_id / market —— 它们是 store 层的
-- 上下文，不在 SQL 里。多用户/多市场隔离是本项目的硬约束（见 CLAUDE.md），所以留痕只能
-- 在 store 方法层插入，走 _user_insert_cols / _market_insert_cols 三件套。
-- 幂等建表：store.py 每次启动都 executescript(_CREATE_TABLES)，老库自动补上，无需 MIGRATIONS。
CREATE TABLE IF NOT EXISTS execution_status_log (
    id                  TEXT PRIMARY KEY,
    execution_plan_id   TEXT NOT NULL,
    ticker              TEXT DEFAULT '',
    from_status         TEXT DEFAULT '',
    to_status           TEXT NOT NULL,
    reason              TEXT DEFAULT '',
    actor               TEXT DEFAULT 'system',   -- system / user / committee / scheduler
    created_at          TEXT NOT NULL,
    user_id             TEXT DEFAULT '',
    market              TEXT DEFAULT 'us_stock'
);
CREATE INDEX IF NOT EXISTS idx_exec_status_log_plan ON execution_status_log(execution_plan_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_exec_status_log_user ON execution_status_log(user_id, market, created_at DESC);

CREATE TABLE IF NOT EXISTS committee_reviews (
    id                  TEXT PRIMARY KEY,
    execution_plan_id   TEXT NOT NULL,
    member_role         TEXT NOT NULL,
    model_provider      TEXT DEFAULT '',
    model_name          TEXT DEFAULT '',
    vote                TEXT DEFAULT 'approve',
    confidence          INTEGER DEFAULT 5,
    score               REAL,
    key_concerns        TEXT DEFAULT '[]',
    suggestions         TEXT DEFAULT '[]',
    result_json         TEXT DEFAULT '{}',
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS committee_consensus (
    id                  TEXT PRIMARY KEY,
    execution_plan_id   TEXT NOT NULL,
    final_verdict       TEXT NOT NULL,
    approval_rate       REAL DEFAULT 0.0,
    vote_detail         TEXT DEFAULT '{}',
    consensus_modifications TEXT DEFAULT '[]',
    final_execution_plan TEXT DEFAULT '[]',
    key_risks_flagged   TEXT DEFAULT '[]',
    minority_opinions   TEXT DEFAULT '[]',
    summary             TEXT DEFAULT '',
    result_json         TEXT DEFAULT '{}',
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS catalyst_tracking (
    id                  TEXT PRIMARY KEY,
    entry_id            TEXT NOT NULL,
    ticker              TEXT NOT NULL,
    catalyst_type       TEXT DEFAULT 'event',
    title               TEXT NOT NULL,
    description         TEXT DEFAULT '',
    expected_date       TEXT,
    actual_date         TEXT,
    impact_level        TEXT DEFAULT 'medium' CHECK(impact_level IN ('low','medium','high','critical')),
    confidence          INTEGER DEFAULT 5,
    status              TEXT DEFAULT 'pending' CHECK(status IN ('pending','monitoring','triggered','expired','cancelled')),
    outcome             TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS trade_feedback (
    id                  TEXT PRIMARY KEY,
    execution_plan_id   TEXT,
    ticker              TEXT NOT NULL,
    feedback_type       TEXT DEFAULT 'rejection',
    reason              TEXT DEFAULT '',
    user_note           TEXT DEFAULT '',
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auto_reviews (
    id                  TEXT PRIMARY KEY,
    sim_trade_id        TEXT,
    ticker              TEXT NOT NULL,
    review_type         TEXT DEFAULT 'trade_close',
    entry_price         REAL,
    exit_price          REAL,
    return_pct          REAL,
    lessons_learned     TEXT DEFAULT '',
    experience_card     TEXT DEFAULT '{}',
    result_json         TEXT DEFAULT '{}',
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vip_accounts (
    id                  TEXT PRIMARY KEY,
    account_ref         TEXT DEFAULT '',
    display_name        TEXT DEFAULT '',
    institution_name    TEXT DEFAULT '',
    account_kind        TEXT NOT NULL DEFAULT 'broker'
                        CHECK(account_kind IN ('bank','broker')),
    is_default          INTEGER DEFAULT 0,
    sort_order          INTEGER DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT DEFAULT '',
    user_id             TEXT DEFAULT '',
    market              TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, account_ref)
);

CREATE TABLE IF NOT EXISTS sim_account (
    id                  TEXT PRIMARY KEY,
    name                TEXT DEFAULT '默认模拟账户',
    initial_capital     REAL DEFAULT 100000.0,
    current_capital     REAL DEFAULT 100000.0,
    cash_balance        REAL DEFAULT 100000.0,
    total_equity        REAL DEFAULT 100000.0,
    total_return_pct    REAL DEFAULT 0.0,
    total_trades        INTEGER DEFAULT 0,
    win_rate            REAL DEFAULT 0.0,
    peak_equity         REAL DEFAULT 0,
    loan_balance        REAL DEFAULT 0,
    account_ref         TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT,
    user_id             TEXT DEFAULT '',
    market              TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, account_ref)
);

CREATE TABLE IF NOT EXISTS sim_positions (
    id                  TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL,
    entry_id            TEXT,
    ticker              TEXT NOT NULL,
    shares              INTEGER DEFAULT 0,
    avg_cost            REAL DEFAULT 0.0,
    current_price       REAL DEFAULT 0.0,
    market_value        REAL DEFAULT 0.0,
    unrealized_pnl      REAL DEFAULT 0.0,
    weight_pct          REAL DEFAULT 0.0,
    opened_at           TEXT NOT NULL,
    updated_at          TEXT
);

CREATE TABLE IF NOT EXISTS sim_trades (
    id                  TEXT PRIMARY KEY,
    account_id          TEXT NOT NULL,
    execution_plan_id   TEXT,
    entry_id            TEXT,
    ticker              TEXT NOT NULL,
    side                TEXT NOT NULL CHECK(side IN ('buy','sell')),
    shares              INTEGER NOT NULL,
    price               REAL NOT NULL,
    amount              REAL NOT NULL,
    commission          REAL DEFAULT 0.0,
    trade_type          TEXT DEFAULT 'entry',
    reasoning           TEXT DEFAULT '',
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_preferences (
    id                  TEXT PRIMARY KEY,
    key                 TEXT NOT NULL UNIQUE,
    value               TEXT NOT NULL,
    category            TEXT DEFAULT 'general',
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS institutional_holders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker        TEXT NOT NULL,
    holder_name   TEXT NOT NULL,
    shares        INTEGER DEFAULT 0,
    value         REAL DEFAULT 0.0,
    pct_held      REAL DEFAULT 0.0,
    date          TEXT DEFAULT '',
    fetched_at    TEXT,
    UNIQUE(ticker, holder_name, date)
);

CREATE TABLE IF NOT EXISTS analyst_ratings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker        TEXT NOT NULL,
    firm          TEXT NOT NULL,
    rating        TEXT DEFAULT '',
    target_price  REAL,
    date          TEXT DEFAULT '',
    fetched_at    TEXT,
    UNIQUE(ticker, firm, date)
);

CREATE TABLE IF NOT EXISTS company_profiles (
    ticker        TEXT NOT NULL,
    raw_json      TEXT DEFAULT '{}',
    sector        TEXT DEFAULT '',
    industry      TEXT DEFAULT '',
    description   TEXT DEFAULT '',
    website       TEXT DEFAULT '',
    employees     INTEGER DEFAULT 0,
    country       TEXT DEFAULT '',
    exchange      TEXT DEFAULT '',
    currency      TEXT DEFAULT '',
    fetched_at    TEXT,
    user_id       TEXT DEFAULT '',
    PRIMARY KEY(ticker, user_id)
);

CREATE TABLE IF NOT EXISTS focus_reports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker      TEXT NOT NULL,
    filename    TEXT DEFAULT '',
    report_text TEXT DEFAULT '',
    char_len    INTEGER DEFAULT 0,
    uploaded_at TEXT,
    user_id     TEXT DEFAULT '',
    market      TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS macro_snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT NOT NULL,
    indicator   TEXT NOT NULL,
    value       REAL,
    change_pct  REAL DEFAULT 0,
    market      TEXT DEFAULT 'global',
    fetched_at  TEXT,
    UNIQUE(date, indicator)
);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id              TEXT PRIMARY KEY,
    start_date      TEXT NOT NULL,
    end_date        TEXT NOT NULL,
    initial_capital REAL DEFAULT 100000.0,
    final_equity    REAL DEFAULT 0.0,
    total_return_pct REAL DEFAULT 0.0,
    sharpe_ratio    REAL DEFAULT 0.0,
    sortino_ratio   REAL DEFAULT 0.0,
    max_drawdown_pct REAL DEFAULT 0.0,
    calmar_ratio    REAL DEFAULT 0.0,
    win_rate_pct    REAL DEFAULT 0.0,
    trade_count     INTEGER DEFAULT 0,
    equity_curve    TEXT DEFAULT '[]',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS layer_performance (
    id              TEXT PRIMARY KEY,
    trade_id        TEXT,
    ticker          TEXT NOT NULL,
    layer           TEXT NOT NULL,           -- L1/L2/L3/L4
    score           REAL DEFAULT 0,          -- 该层归因评分(1-10 或偏差%)
    assessment      TEXT DEFAULT '',
    return_pct      REAL DEFAULT 0,          -- 本次交易最终收益%
    created_at      TEXT NOT NULL,
    user_id         TEXT DEFAULT '',
    market          TEXT DEFAULT 'us_stock'
);

-- ══ 决策运行台账（2026-10）：每轮 L1→L4+投委会 一行，记「输入/产出/参与模型」，
--    并在 T+5 回填「这轮建议后来怎么样了」。现有表都按单笔/单层存，缺这条跨层、跨日的主线。══
CREATE TABLE IF NOT EXISTS decision_runs (
    id                  TEXT PRIMARY KEY,
    run_date            TEXT NOT NULL,            -- 北京日期
    trigger             TEXT DEFAULT 'daily',     -- daily | refresh | manual
    market              TEXT NOT NULL DEFAULT 'us_stock',
    user_id             TEXT DEFAULT '',
    -- 输入快照（这轮决策看到的世界）
    l1_id               TEXT DEFAULT '',
    l2_id               TEXT DEFAULT '',
    l2_equity_pct       REAL,                     -- L2 目标权益%
    equity_pct_before   REAL,                     -- 决策前实际权益%（按当时市值）
    -- 产出（这轮决策做了什么）
    l3_count            INTEGER DEFAULT 0,
    l4_count            INTEGER DEFAULT 0,
    committee_total     INTEGER DEFAULT 0,
    committee_approved  INTEGER DEFAULT 0,
    committee_rejected  INTEGER DEFAULT 0,
    committee_blocked_independence INTEGER DEFAULT 0,
    executed_count      INTEGER DEFAULT 0,
    -- 参与模型（交叉验证是否真的"交叉"）
    provider_count      INTEGER DEFAULT 0,
    providers           TEXT DEFAULT '',          -- 逗号分隔
    -- 事后结果（T+N 回填）
    outcome_due_date    TEXT DEFAULT '',
    outcome_status      TEXT DEFAULT 'pending',   -- pending | settled | void
    equity_pct_after    REAL,
    equity_change_pct   REAL,                     -- 权益变化（百分点）
    -- 对账：本轮「本该朝 L2 目标收窄多少」vs「实际收窄多少」的偏差（百分点，正=更远离目标）。
    -- 与 equity_change_pct 的区别：后者只说"变了多少"，不知道"该不该变"。
    -- 判据：有执行单却没朝目标收窄，或没执行单却大幅偏离 → 都是口径漂移，需人看。
    drift_pct           REAL,
    notes               TEXT DEFAULT '',
    meta_json           TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decision_runs_date ON decision_runs(user_id, market, run_date DESC);
CREATE INDEX IF NOT EXISTS idx_decision_runs_pending ON decision_runs(outcome_status, outcome_due_date);

-- ══ VIP 私人财务顾问：规范组合模型（D1）+ 报告（D6）见 docs/VIP_ADVISOR_TECH_SPEC.md §2.2/§2.5 ══
CREATE TABLE IF NOT EXISTS instruments (
    id              TEXT PRIMARY KEY,
    symbol          TEXT NOT NULL,
    instrument_type TEXT NOT NULL DEFAULT 'stock'
                    CHECK(instrument_type IN
                        ('stock','etf','fund','bond','cash','option','future','structured')),
    name            TEXT DEFAULT '',
    currency        TEXT NOT NULL DEFAULT 'USD',
    exchange        TEXT DEFAULT '',
    isin            TEXT DEFAULT '',
    underlying      TEXT DEFAULT '',
    option_type     TEXT DEFAULT '' CHECK(option_type IN ('','call','put')),
    strike          REAL DEFAULT 0,
    expiry          TEXT DEFAULT '',
    multiplier      REAL DEFAULT 1,
    extra           TEXT DEFAULT '{}',
    source_doc_id   TEXT DEFAULT '',
    source_page     INTEGER DEFAULT 0,
    confidence      REAL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
    created_at      TEXT NOT NULL,
    updated_at      TEXT DEFAULT '',
    user_id         TEXT DEFAULT '',
    market          TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, symbol, instrument_type, expiry, strike, option_type)
);
CREATE TABLE IF NOT EXISTS positions (
    id                TEXT PRIMARY KEY,
    instrument_id     TEXT NOT NULL,
    account_ref       TEXT DEFAULT '',
    as_of_date        TEXT NOT NULL,
    quantity          REAL NOT NULL DEFAULT 0,
    avg_cost          REAL DEFAULT 0,
    currency          TEXT NOT NULL DEFAULT 'USD',
    market_price      REAL DEFAULT 0,
    market_value      REAL DEFAULT 0,
    fx_rate           REAL DEFAULT 1.0,
    market_value_base REAL DEFAULT 0,
    cost_basis        REAL DEFAULT 0,
    unrealized_pnl    REAL DEFAULT 0,
    weight_pct        REAL DEFAULT 0,
    source_doc_id     TEXT DEFAULT '',
    source_page       INTEGER DEFAULT 0,
    confidence        REAL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
    created_at        TEXT NOT NULL,
    user_id           TEXT DEFAULT '',
    market            TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, account_ref, instrument_id, as_of_date),
    FOREIGN KEY(instrument_id) REFERENCES instruments(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS transactions (
    id            TEXT PRIMARY KEY,
    instrument_id TEXT DEFAULT '',
    account_ref   TEXT DEFAULT '',
    txn_type      TEXT NOT NULL
                  CHECK(txn_type IN
                    ('buy','sell','dividend','interest','fee','tax',
                     'deposit','withdrawal','split','transfer_in','transfer_out',
                     'opt_exercise','opt_assign','opt_expire')),
    trade_date    TEXT NOT NULL,
    settle_date   TEXT DEFAULT '',
    quantity      REAL DEFAULT 0,
    price         REAL DEFAULT 0,
    gross_amount  REAL DEFAULT 0,
    fee           REAL DEFAULT 0,
    tax           REAL DEFAULT 0,
    net_amount    REAL DEFAULT 0,
    currency      TEXT NOT NULL DEFAULT 'USD',
    fx_rate       REAL DEFAULT 1.0,
    external_id   TEXT DEFAULT '',
    description   TEXT DEFAULT '',
    source_doc_id TEXT DEFAULT '',
    source_page   INTEGER DEFAULT 0,
    confidence    REAL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
    created_at    TEXT NOT NULL,
    user_id       TEXT DEFAULT '',
    market        TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, account_ref, external_id),
    FOREIGN KEY(instrument_id) REFERENCES instruments(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS vip_reports (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL DEFAULT 'periodic'
                 CHECK(kind IN ('periodic','alert','import_snapshot')),
    period       TEXT DEFAULT '',
    report_md    TEXT DEFAULT '',
    payload_json TEXT DEFAULT '{}',
    alert_key    TEXT DEFAULT '',
    account_ref  TEXT DEFAULT '',
    created_at   TEXT NOT NULL,
    user_id      TEXT DEFAULT '',
    market       TEXT DEFAULT 'us_stock'
);
CREATE TABLE IF NOT EXISTS vip_derivative_terms (
    id                TEXT PRIMARY KEY,
    source_file_name  TEXT DEFAULT '',
    source_file_hash  TEXT DEFAULT '',
    broker            TEXT DEFAULT '',
    product_family    TEXT DEFAULT '',
    underlying_symbol TEXT DEFAULT '',
    currency          TEXT DEFAULT 'USD',
    terms_json        TEXT DEFAULT '{}',
    rationale_ref     TEXT DEFAULT '',
    account_ref       TEXT DEFAULT '',
    lot_key           TEXT DEFAULT '',   -- 同标的多笔头寸判别键(strike:maturity)，避免野村双 ORCL 折叠
    is_indicative     INTEGER DEFAULT 0, -- 1=产品介绍/推介稿(非成交持仓)，读路径一律隐藏，不计入持仓/报告
    created_at        TEXT NOT NULL,
    user_id           TEXT DEFAULT '',
    market            TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, account_ref, source_file_hash, product_family, underlying_symbol, lot_key)
);
CREATE TABLE IF NOT EXISTS vip_imports (
    id              TEXT PRIMARY KEY,
    file_name       TEXT DEFAULT '',
    file_hash       TEXT DEFAULT '',
    file_type       TEXT DEFAULT '',   -- pdf / csv / excel / unknown
    detected_kind   TEXT DEFAULT '',   -- monthly_statement / trade_confirm / accumulator / mli / unknown ...
    status          TEXT NOT NULL DEFAULT 'imported'
                    CHECK(status IN ('imported','duplicate','rejected','unparseable')),
    summary         TEXT DEFAULT '',       -- 人类可读摘要（金额已脱敏，不存明文 PII）
    key_metrics_json TEXT DEFAULT '{}',    -- {n_positions,n_transactions,period_end,broker,...} 非明文金额
    reason          TEXT DEFAULT '',
    account_ref     TEXT DEFAULT '',
    created_at      TEXT NOT NULL,
    user_id         TEXT DEFAULT '',
    market          TEXT DEFAULT 'us_stock',
    UNIQUE(user_id, market, account_ref, file_hash)
);
-- 转发银行邮件解读记录（管理员专用收信管道）：一封邮件一条，msgid 邮件级幂等
CREATE TABLE IF NOT EXISTS mail_ingest_log (
    id               TEXT PRIMARY KEY,
    msgid            TEXT NOT NULL UNIQUE,     -- 邮件 Message-Id，重复投递跳过
    sender           TEXT DEFAULT '',
    summary          TEXT DEFAULT '',          -- 正文 LLM 摘要（脱敏）
    n_body_txn       INTEGER DEFAULT 0,        -- 正文抽出的交易笔数（进待确认队列）
    attachments_json TEXT DEFAULT '[]',        -- [{file_name,status,detected_kind,summary}]
    status           TEXT NOT NULL DEFAULT 'processed'
                     CHECK(status IN ('processed','rejected','error')),
    reason           TEXT DEFAULT '',          -- rejected/error 原因（如 unknown_sender）
    created_at       TEXT NOT NULL,
    user_id          TEXT DEFAULT '',
    market           TEXT DEFAULT 'us_stock'
);
-- 正文 LLM 抽取的交易待确认队列：管理员确认后才写账户
CREATE TABLE IF NOT EXISTS vip_mail_confirm_pending (
    id          TEXT PRIMARY KEY,
    msgid       TEXT DEFAULT '',
    account_ref TEXT DEFAULT '',
    txn_json    TEXT NOT NULL DEFAULT '{}',    -- 单笔 StatementTransaction 序列化
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending','confirmed','rejected')),
    created_at  TEXT NOT NULL,
    user_id     TEXT DEFAULT '',
    market      TEXT DEFAULT 'us_stock'
);
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY, title TEXT DEFAULT '', summary TEXT DEFAULT '',
    summarized_upto TEXT DEFAULT '', msg_count INTEGER DEFAULT 0,
    status TEXT DEFAULT 'active' CHECK(status IN ('active','archived')),
    account_ref TEXT DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT DEFAULT '',
    user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock'
);
CREATE TABLE IF NOT EXISTS chat_messages (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user','assistant','tool')),
    content TEXT DEFAULT '', tool_calls TEXT DEFAULT '[]', tool_name TEXT DEFAULT '',
    provider TEXT DEFAULT '', model TEXT DEFAULT '',
    in_tokens INTEGER DEFAULT 0, out_tokens INTEGER DEFAULT 0, fail_reason TEXT DEFAULT '',
    account_ref TEXT DEFAULT '',
    created_at TEXT NOT NULL, user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
    FOREIGN KEY(session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
);
-- ── 互动留言系统（每用户一个私有留言板；板主=user_id，严格隔离，跨板不可见） ──
CREATE TABLE IF NOT EXISTS forum_posts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,                 -- 板主（隔离键，_user_filter 自动附加）
    author_type     TEXT NOT NULL DEFAULT 'ai' CHECK(author_type IN ('user','ai')),
    author_role_key TEXT DEFAULT '',               -- AI 帖=角色 key(如 committee_value)；用户帖=''
    title           TEXT DEFAULT '',
    body            TEXT NOT NULL,
    ticker          TEXT DEFAULT '',               -- 可选：关联标的
    content_hash    TEXT DEFAULT '',               -- 规范化正文哈希，去重用（由 forum_moderation 计算）
    comments_closed INTEGER DEFAULT 0,             -- 管理员关评
    deleted         INTEGER DEFAULT 0,             -- 软删除（保留行可审计）
    created_at      TEXT NOT NULL                  -- UTC ISO
);
CREATE TABLE IF NOT EXISTS forum_replies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,
    post_id         INTEGER NOT NULL,
    author_type     TEXT NOT NULL DEFAULT 'ai' CHECK(author_type IN ('user','ai')),
    author_role_key TEXT DEFAULT '',
    body            TEXT NOT NULL,
    content_hash    TEXT DEFAULT '',
    deleted         INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL,
    FOREIGN KEY(post_id) REFERENCES forum_posts(id) ON DELETE CASCADE
);
-- AI 人性化身份 override（每板每角色一行；未建行=读 forum_identity.DEFAULT_IDENTITIES 默认值）
CREATE TABLE IF NOT EXISTS forum_ai_identities (
    user_id          TEXT NOT NULL,
    role_key         TEXT NOT NULL,
    display_name     TEXT DEFAULT '',
    gender           TEXT DEFAULT '',
    age              TEXT DEFAULT '',              -- TEXT：容纳空/区间，不强制 int
    persona_identity TEXT DEFAULT '',             -- 身份设定（如"二十年基本面老将"）
    personality      TEXT DEFAULT '',
    bio              TEXT DEFAULT '',
    banned           INTEGER DEFAULT 0,            -- 管理员禁言该角色
    updated_at       TEXT DEFAULT '',
    PRIMARY KEY (user_id, role_key)
);
-- AI 每日发言配额计数（day=北京自然日 _today()；每角色≤20 硬护栏 + 全板 SUM<daily_cap）
CREATE TABLE IF NOT EXISTS forum_ai_daily (
    user_id     TEXT NOT NULL,
    role_key    TEXT NOT NULL,
    day         TEXT NOT NULL,
    post_count  INTEGER DEFAULT 0,
    PRIMARY KEY (user_id, role_key, day)
);
-- AI 发言流水（每次 AI 自主发言一行，UTC 时间戳）。滚动窗口配额由它算（近 6h 全板 ≤ daily_cap）：
-- 日粒度的 forum_ai_daily 给不了日内节奏，故另记流水。只记「自主轮」发言，被动回应用户不计入。
CREATE TABLE IF NOT EXISTS forum_ai_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    role_key    TEXT NOT NULL,
    kind        TEXT DEFAULT '',   -- post / reply
    created_at  TEXT NOT NULL      -- UTC ISO（比对用 _now_iso 口径）
);
-- 待回应队列：用户发帖/回帖落库即入队，由后续 AI 轮次择机回应（不即时、不计配额）。
-- 解决「用户一发言就秒回 + 秒回量冲垮全板配额」：AI 只标记待办，稍后主动挑一条回应，并删行。
CREATE TABLE IF NOT EXISTS forum_ai_pending (
    post_id     INTEGER NOT NULL,
    user_id     TEXT NOT NULL,
    created_at  TEXT NOT NULL,     -- UTC ISO，入队时刻（供「至少隔 N 分钟再回」的最小延迟）
    PRIMARY KEY (post_id)
);
-- 每用户留言板设置（opt-in：AI 自主发帖默认关）
CREATE TABLE IF NOT EXISTS forum_settings (
    user_id     TEXT PRIMARY KEY,
    ai_enabled  INTEGER DEFAULT 0,
    daily_cap   INTEGER DEFAULT 20,
    updated_at  TEXT DEFAULT ''
);
"""

CREATE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_snapshots_ticker_date ON market_snapshots(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_news_ticker_date ON news_digest(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_filings_ticker ON sec_filings(ticker, filed_date DESC);
CREATE INDEX IF NOT EXISTS idx_insider_ticker ON insider_trades(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_options_ticker ON options_activity(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_earnings_ticker ON earnings_reports(ticker, report_date DESC);
CREATE INDEX IF NOT EXISTS idx_budget_date ON llm_budget(date);
CREATE INDEX IF NOT EXISTS idx_watchlist_tier ON watchlist(tier, composite_score DESC);
CREATE INDEX IF NOT EXISTS idx_focus_reports_key ON focus_reports(ticker, user_id, market, uploaded_at DESC);
CREATE INDEX IF NOT EXISTS idx_uzi_entry ON uzi_analyses(entry_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_uzi_ticker ON uzi_analyses(ticker, analysis_type);
CREATE INDEX IF NOT EXISTS idx_intelligence_entry ON stock_intelligence(entry_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_intelligence_ticker ON stock_intelligence(ticker, version DESC);
CREATE INDEX IF NOT EXISTS idx_strategy_entry ON strategy_records(entry_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_strategy_ticker ON strategy_records(ticker, version DESC);
CREATE INDEX IF NOT EXISTS idx_strategy_signal ON strategy_records(signal, confidence DESC);
CREATE INDEX IF NOT EXISTS idx_macro_version ON macro_strategies(version DESC);
CREATE INDEX IF NOT EXISTS idx_macro_status ON macro_strategies(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_strategic_version ON strategic_plans(version DESC);
CREATE INDEX IF NOT EXISTS idx_strategic_macro ON strategic_plans(macro_strategy_id);
CREATE INDEX IF NOT EXISTS idx_tactical_date ON tactical_plans(plan_date DESC);
CREATE INDEX IF NOT EXISTS idx_tactical_ticker ON tactical_plans(ticker, plan_date DESC);
CREATE INDEX IF NOT EXISTS idx_tactical_strategic ON tactical_plans(strategic_plan_id);
CREATE INDEX IF NOT EXISTS idx_execution_status ON execution_plans(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_execution_ticker ON execution_plans(ticker, status);
CREATE INDEX IF NOT EXISTS idx_committee_execution ON committee_reviews(execution_plan_id);
CREATE INDEX IF NOT EXISTS idx_consensus_execution ON committee_consensus(execution_plan_id);
CREATE INDEX IF NOT EXISTS idx_catalyst_entry ON catalyst_tracking(entry_id, status);
CREATE INDEX IF NOT EXISTS idx_catalyst_ticker ON catalyst_tracking(ticker, expected_date);
CREATE INDEX IF NOT EXISTS idx_feedback_ticker ON trade_feedback(ticker, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sim_trades_ticker ON sim_trades(ticker, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sim_positions_account ON sim_positions(account_id);
CREATE INDEX IF NOT EXISTS idx_inst_holders_ticker ON institutional_holders(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_analyst_ratings_ticker ON analyst_ratings(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_vip_imports_user ON vip_imports(user_id, market, account_ref, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_forum_posts_board ON forum_posts(user_id, deleted, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_forum_posts_role ON forum_posts(user_id, author_role_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_forum_replies_post ON forum_replies(user_id, post_id, deleted, created_at);
"""

MIGRATIONS: list[str] = [
    # 8B.4: experience_cards table
    """CREATE TABLE IF NOT EXISTS experience_cards (
        id              TEXT PRIMARY KEY,
        scope           TEXT DEFAULT 'global'
                            CHECK(scope IN ('global','sector','ticker','vip_portfolio','vip_macro','vip_ticker')),
        scope_key       TEXT DEFAULT '',
        category        TEXT DEFAULT 'lesson' CHECK(category IN ('pattern','lesson','rule')),
        title           TEXT NOT NULL,
        content         TEXT NOT NULL,
        evidence        TEXT DEFAULT '[]',
        confidence      REAL DEFAULT 0.5,
        applied_count   INTEGER DEFAULT 0,
        source_review_id TEXT,
        created_at      TEXT NOT NULL,
        updated_at      TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_exp_scope ON experience_cards(scope, scope_key)",
    "CREATE INDEX IF NOT EXISTS idx_exp_confidence ON experience_cards(confidence DESC)",
    "CREATE INDEX IF NOT EXISTS idx_auto_reviews_ticker ON auto_reviews(ticker, created_at DESC)",
    # 9A: tuning_log table
    """CREATE TABLE IF NOT EXISTS tuning_log (
        id              TEXT PRIMARY KEY,
        type            TEXT DEFAULT 'weight' CHECK(type IN ('weight','threshold','prompt','rule')),
        parameter_name  TEXT NOT NULL,
        old_value       TEXT DEFAULT '',
        new_value       TEXT DEFAULT '',
        reason          TEXT DEFAULT '',
        evidence        TEXT DEFAULT '[]',
        status          TEXT DEFAULT 'proposed' CHECK(status IN ('proposed','approved','rejected')),
        proposed_at     TEXT NOT NULL,
        decided_at      TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_tuning_status ON tuning_log(status, proposed_at DESC)",
    # Phase 16B: 多用户 — 为所有表添加 user_id 列
    "ALTER TABLE watchlist ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE market_snapshots ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE news_digest ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE sec_filings ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE insider_trades ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE options_activity ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE earnings_reports ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE llm_budget ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE pipeline_status ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE budget_config ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE uzi_analyses ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE stock_intelligence ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE strategy_records ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE macro_strategies ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE strategic_plans ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE tactical_plans ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE execution_plans ADD COLUMN user_id TEXT DEFAULT ''",
    # 挂单交易（限价单）：resting_until 非空 = 该 confirmed 计划正挂单等待成交
    "ALTER TABLE execution_plans ADD COLUMN resting_since TEXT DEFAULT ''",
    "ALTER TABLE execution_plans ADD COLUMN resting_until TEXT DEFAULT ''",
    "ALTER TABLE committee_reviews ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE committee_consensus ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE catalyst_tracking ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE trade_feedback ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE auto_reviews ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE sim_account ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE sim_positions ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE sim_trades ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE user_preferences ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE experience_cards ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE tuning_log ADD COLUMN user_id TEXT DEFAULT ''",
    # 索引
    "CREATE INDEX IF NOT EXISTS idx_watchlist_user ON watchlist(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_snapshots_user ON market_snapshots(user_id)",
    "ALTER TABLE market_snapshots ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "CREATE INDEX IF NOT EXISTS idx_intelligence_user ON stock_intelligence(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_strategy_user ON strategy_records(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_macro_user ON macro_strategies(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_sim_account_user ON sim_account(user_id)",
    # watchlist 唯一约束需要包含 user_id — 用新索引实现（旧 UNIQUE(ticker) 不能 ALTER）
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_watchlist_user_ticker ON watchlist(user_id, ticker)",
    # 17A.5: 机构持仓与分析师评级表 user_id
    "ALTER TABLE institutional_holders ADD COLUMN user_id TEXT DEFAULT ''",
    "ALTER TABLE analyst_ratings ADD COLUMN user_id TEXT DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS idx_inst_holders_user ON institutional_holders(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_analyst_ratings_user ON analyst_ratings(user_id)",
    "ALTER TABLE backtest_runs ADD COLUMN user_id TEXT DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS idx_backtest_user ON backtest_runs(user_id)",
    # 17D.4: 催化剂结果判定字段
    "ALTER TABLE catalyst_tracking ADD COLUMN outcome_impact REAL DEFAULT 0",
    "ALTER TABLE catalyst_tracking ADD COLUMN judged_at TEXT",
    # 17F.4: A/B 对比快照表
    """CREATE TABLE IF NOT EXISTS ab_snapshots (
        id          TEXT PRIMARY KEY,
        label       TEXT NOT NULL,
        params_json TEXT DEFAULT '{}',
        user_id     TEXT DEFAULT '',
        created_at  TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ab_snapshots_user ON ab_snapshots(user_id, created_at DESC)",
    # Phase 18B: 资金操作记录表
    """CREATE TABLE IF NOT EXISTS sim_fund_ops (
        id          TEXT PRIMARY KEY,
        account_id  TEXT NOT NULL,
        op_type     TEXT NOT NULL CHECK(op_type IN ('deposit','withdraw')),
        amount      REAL NOT NULL,
        note        TEXT DEFAULT '',
        created_at  TEXT NOT NULL,
        user_id     TEXT DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_fund_ops_user ON sim_fund_ops(user_id, created_at DESC)",
    # Phase 19A: sim_trades 滑点记录
    "ALTER TABLE sim_trades ADD COLUMN slippage_bps REAL DEFAULT 0",
    # Phase 19D: experience_cards 置信度动态更新
    "ALTER TABLE experience_cards ADD COLUMN win_count INTEGER DEFAULT 0",
    "ALTER TABLE experience_cards ADD COLUMN loss_count INTEGER DEFAULT 0",
    "ALTER TABLE experience_cards ADD COLUMN last_applied_at TEXT",
    # Phase 19F: market_snapshots 数据质量标记
    "ALTER TABLE market_snapshots ADD COLUMN data_quality TEXT DEFAULT 'normal'",
    # 2026-11：未收盘 bar 语义。盘中触发的决策会用当时的价写当日快照，之后这根 bar 就成了
    # "最新收盘价"，被 L2 缺口、L4 定股、硬止损巡检一起消费——等于把盘中价当收盘价用。
    # provisional = 该收盘日尚未结束，值可能变；查询/回测默认忽略，收盘后下一次写入转 completed。
    "ALTER TABLE market_snapshots ADD COLUMN bar_status TEXT DEFAULT 'completed'",
    # 2026-11 省流：情报聚合输入的指纹。与上一版一致 → 跳过 LLM，直接复用简报。
    "ALTER TABLE stock_intelligence ADD COLUMN aggregate_fingerprint TEXT DEFAULT ''",
    # 2026-11 省流：策略生成输入的指纹（情报版本 + 上一版策略版本）。未变 → 跳过 LLM 重新生成。
    "ALTER TABLE strategy_records ADD COLUMN input_fingerprint TEXT DEFAULT ''",
    "ALTER TABLE market_snapshots ADD COLUMN quality_notes TEXT DEFAULT ''",
    # Phase 20A: 投资论点追踪系统
    """CREATE TABLE IF NOT EXISTS investment_theses (
        id              TEXT PRIMARY KEY,
        entry_id        TEXT NOT NULL,
        ticker          TEXT NOT NULL,
        thesis_title    TEXT NOT NULL,
        thesis_summary  TEXT DEFAULT '',
        conviction      TEXT DEFAULT 'medium',
        status          TEXT DEFAULT 'active',
        time_horizon    TEXT DEFAULT 'medium_term',
        created_at      TEXT NOT NULL,
        updated_at      TEXT,
        invalidated_at  TEXT,
        user_id         TEXT DEFAULT '',
        FOREIGN KEY (entry_id) REFERENCES watchlist(id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS thesis_pillars (
        id              TEXT PRIMARY KEY,
        thesis_id       TEXT NOT NULL,
        pillar_text     TEXT NOT NULL,
        falsification   TEXT NOT NULL DEFAULT '',
        status          TEXT DEFAULT 'intact',
        weight          REAL DEFAULT 1.0,
        created_at      TEXT NOT NULL,
        updated_at      TEXT,
        FOREIGN KEY (thesis_id) REFERENCES investment_theses(id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS thesis_evidence_log (
        id              TEXT PRIMARY KEY,
        thesis_id       TEXT NOT NULL,
        pillar_id       TEXT,
        date            TEXT NOT NULL,
        data_point      TEXT NOT NULL,
        direction       TEXT DEFAULT 'neutral',
        thesis_impact   TEXT DEFAULT 'no_change',
        recommended_action TEXT DEFAULT 'hold',
        conviction_before TEXT DEFAULT 'medium',
        conviction_after TEXT DEFAULT 'medium',
        source          TEXT DEFAULT '',
        created_at      TEXT NOT NULL,
        user_id         TEXT DEFAULT '',
        FOREIGN KEY (thesis_id) REFERENCES investment_theses(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_thesis_entry ON investment_theses(entry_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_thesis_ticker ON investment_theses(ticker, status)",
    "CREATE INDEX IF NOT EXISTS idx_thesis_user ON investment_theses(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_pillar_thesis ON thesis_pillars(thesis_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_thesis ON thesis_evidence_log(thesis_id, date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_evidence_user ON thesis_evidence_log(user_id, date DESC)",
    # Phase 20B: 催化剂四维分类升级
    "ALTER TABLE catalyst_tracking ADD COLUMN source_category TEXT DEFAULT 'other'",
    "ALTER TABLE catalyst_tracking ADD COLUMN impact_color TEXT DEFAULT 'yellow'",
    "ALTER TABLE catalyst_tracking ADD COLUMN direction TEXT DEFAULT 'neutral'",
    "ALTER TABLE catalyst_tracking ADD COLUMN time_window TEXT DEFAULT ''",
    "ALTER TABLE catalyst_tracking ADD COLUMN position_implication TEXT DEFAULT ''",
    # Phase 20D: 三场景估值
    """CREATE TABLE IF NOT EXISTS scenario_valuations (
        id              TEXT PRIMARY KEY,
        entry_id        TEXT NOT NULL,
        ticker          TEXT NOT NULL,
        strategic_plan_id TEXT,
        bear_price      REAL,
        bear_probability REAL DEFAULT 0.2,
        bear_rationale  TEXT DEFAULT '',
        base_price      REAL,
        base_probability REAL DEFAULT 0.6,
        base_rationale  TEXT DEFAULT '',
        bull_price      REAL,
        bull_probability REAL DEFAULT 0.2,
        bull_rationale  TEXT DEFAULT '',
        current_price   REAL,
        expected_return_pct REAL DEFAULT 0,
        risk_reward_ratio REAL DEFAULT 0,
        valuation_method TEXT DEFAULT 'relative',
        created_at      TEXT NOT NULL,
        updated_at      TEXT,
        user_id         TEXT DEFAULT '',
        FOREIGN KEY (entry_id) REFERENCES watchlist(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_valuation_entry ON scenario_valuations(entry_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_valuation_ticker ON scenario_valuations(ticker, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_valuation_user ON scenario_valuations(user_id)",
    # ── Phase 21: 美股/A股市场隔离 ──
    "ALTER TABLE macro_strategies ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE strategic_plans ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE tactical_plans ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE execution_plans ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE committee_reviews ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE committee_consensus ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE sim_account ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE sim_positions ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE sim_trades ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE trade_feedback ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE auto_reviews ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE investment_theses ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE scenario_valuations ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "ALTER TABLE experience_cards ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "CREATE INDEX IF NOT EXISTS idx_macro_market ON macro_strategies(market, status)",
    "CREATE INDEX IF NOT EXISTS idx_strategic_market ON strategic_plans(market, status)",
    "CREATE INDEX IF NOT EXISTS idx_tactical_market ON tactical_plans(market, plan_date)",
    "CREATE INDEX IF NOT EXISTS idx_execution_market ON execution_plans(market, status)",
    "CREATE INDEX IF NOT EXISTS idx_sim_account_market ON sim_account(market, user_id)",
    "CREATE INDEX IF NOT EXISTS idx_sim_positions_market ON sim_positions(market, account_id)",
    "CREATE INDEX IF NOT EXISTS idx_sim_trades_market ON sim_trades(market, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_trade_feedback_market ON trade_feedback(market)",
    "CREATE INDEX IF NOT EXISTS idx_auto_reviews_market ON auto_reviews(market)",
    "CREATE INDEX IF NOT EXISTS idx_theses_market ON investment_theses(market, status)",
    "CREATE INDEX IF NOT EXISTS idx_valuations_market ON scenario_valuations(market, ticker)",
    "CREATE INDEX IF NOT EXISTS idx_experience_market ON experience_cards(market)",
    "ALTER TABLE catalyst_tracking ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "CREATE INDEX IF NOT EXISTS idx_catalyst_market ON catalyst_tracking(market, status)",
    "ALTER TABLE sim_fund_ops ADD COLUMN market TEXT DEFAULT 'us_stock'",
    "CREATE INDEX IF NOT EXISTS idx_fund_ops_market ON sim_fund_ops(market)",
    # ── Phase 22A: AI 模型评分校准 + 会议历史记录 ──
    """CREATE TABLE IF NOT EXISTS model_accuracy (
        id              TEXT PRIMARY KEY,
        model_provider  TEXT NOT NULL,
        model_name      TEXT NOT NULL,
        role_context     TEXT DEFAULT '',
        ticker          TEXT NOT NULL,
        prediction_type TEXT NOT NULL,
        prediction_value TEXT NOT NULL,
        prediction_date TEXT NOT NULL,
        outcome_value   TEXT DEFAULT '',
        outcome_date    TEXT DEFAULT '',
        is_correct      INTEGER DEFAULT -1,
        score_delta     REAL DEFAULT 0,
        created_at      TEXT NOT NULL,
        updated_at      TEXT DEFAULT '',
        user_id         TEXT DEFAULT '',
        market          TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_model_acc_model ON model_accuracy(model_provider, model_name)",
    "CREATE INDEX IF NOT EXISTS idx_model_acc_ticker ON model_accuracy(ticker)",
    "CREATE INDEX IF NOT EXISTS idx_model_acc_role ON model_accuracy(role_context)",
    "CREATE INDEX IF NOT EXISTS idx_model_acc_date ON model_accuracy(prediction_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_model_acc_user ON model_accuracy(user_id)",
    """CREATE TABLE IF NOT EXISTS model_ratings (
        id              TEXT PRIMARY KEY,
        model_provider  TEXT NOT NULL,
        model_name      TEXT NOT NULL,
        role_context     TEXT DEFAULT '',
        total_predictions INTEGER DEFAULT 0,
        correct_predictions INTEGER DEFAULT 0,
        accuracy_rate   REAL DEFAULT 0.5,
        avg_score_delta REAL DEFAULT 0,
        calibration_weight REAL DEFAULT 1.0,
        last_calibrated TEXT DEFAULT '',
        created_at      TEXT NOT NULL,
        updated_at      TEXT DEFAULT '',
        user_id         TEXT DEFAULT '',
        market          TEXT DEFAULT 'us_stock'
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_model_ratings_unique ON model_ratings(model_provider, model_name, role_context, user_id, market)",
    """CREATE TABLE IF NOT EXISTS meeting_records (
        id              TEXT PRIMARY KEY,
        meeting_type    TEXT NOT NULL,
        analysis_id     TEXT DEFAULT '',
        execution_plan_id TEXT DEFAULT '',
        market          TEXT DEFAULT 'us_stock',
        title           TEXT NOT NULL,
        participants    TEXT DEFAULT '[]',
        tickers_discussed TEXT DEFAULT '[]',
        final_verdict   TEXT DEFAULT '',
        final_ranking   TEXT DEFAULT '[]',
        key_agreements  TEXT DEFAULT '[]',
        key_disagreements TEXT DEFAULT '[]',
        risk_warnings   TEXT DEFAULT '[]',
        investment_thesis TEXT DEFAULT '',
        transcript_json TEXT DEFAULT '[]',
        result_json     TEXT DEFAULT '{}',
        model_predictions TEXT DEFAULT '[]',
        duration_seconds INTEGER DEFAULT 0,
        total_tokens     INTEGER DEFAULT 0,
        created_at      TEXT NOT NULL,
        user_id         TEXT DEFAULT '',
        outcome_recorded INTEGER DEFAULT 0,
        outcome_summary TEXT DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_meeting_type ON meeting_records(meeting_type, market)",
    "CREATE INDEX IF NOT EXISTS idx_meeting_date ON meeting_records(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_meeting_user ON meeting_records(user_id)",
    # ── Phase 23: 统一 AI 配置系统 ──
    """CREATE TABLE IF NOT EXISTS ai_role_config (
        id              TEXT PRIMARY KEY,
        role_key        TEXT NOT NULL,
        role_label      TEXT NOT NULL,
        role_group      TEXT NOT NULL,
        slot_index      INTEGER DEFAULT 0,
        provider        TEXT NOT NULL,
        model           TEXT NOT NULL,
        is_active       INTEGER DEFAULT 1,
        created_at      TEXT NOT NULL,
        updated_at      TEXT DEFAULT '',
        user_id         TEXT DEFAULT '',
        UNIQUE(role_key, slot_index, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ai_role_config_role ON ai_role_config(role_key, user_id)",
    "CREATE INDEX IF NOT EXISTS idx_ai_role_config_group ON ai_role_config(role_group)",
    """CREATE TABLE IF NOT EXISTS model_capability_test (
        id              TEXT PRIMARY KEY,
        provider        TEXT NOT NULL,
        model           TEXT NOT NULL,
        test_type       TEXT NOT NULL,
        score           REAL DEFAULT 0,
        raw_result      TEXT DEFAULT '{}',
        tested_at       TEXT NOT NULL,
        user_id         TEXT DEFAULT '',
        UNIQUE(provider, model, test_type, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_model_cap_test ON model_capability_test(provider, model, user_id)",
    # ── 反向分析：从企业代码反推瓶颈环节并评分，结果持久化 ──
    """CREATE TABLE IF NOT EXISTS reverse_analyses (
        id              TEXT PRIMARY KEY,
        ticker          TEXT NOT NULL,
        company_name    TEXT DEFAULT '',
        company_name_cn TEXT DEFAULT '',
        market          TEXT DEFAULT 'us_stock',
        sector          TEXT DEFAULT '',
        bottleneck_node TEXT DEFAULT '',
        quality_score   REAL DEFAULT 0,
        alpha_score     REAL DEFAULT 0,
        final_score     REAL DEFAULT 0,
        source          TEXT DEFAULT 'llm',
        matched_analysis_id TEXT DEFAULT '',
        owner_analysis_id TEXT DEFAULT '',
        result_json     TEXT DEFAULT '{}',
        created_at      TEXT NOT NULL,
        updated_at      TEXT DEFAULT '',
        user_id         TEXT DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_reverse_ticker ON reverse_analyses(ticker, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_reverse_market ON reverse_analyses(market, user_id)",
    # ── L1 宏观：快照记录变动率，兜底读库时不再丢失 change_pct ──
    "ALTER TABLE macro_snapshots ADD COLUMN change_pct REAL DEFAULT 0",
    # P0-3：新决策记录绑定不可变研究快照；NULL 仅保留旧数据读取兼容。
    "ALTER TABLE macro_strategies ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE macro_strategies ADD COLUMN strategy_version TEXT",
    "ALTER TABLE strategic_plans ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE strategic_plans ADD COLUMN strategy_version TEXT",
    "ALTER TABLE tactical_plans ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE tactical_plans ADD COLUMN strategy_version TEXT",
    "ALTER TABLE execution_plans ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE execution_plans ADD COLUMN strategy_version TEXT",
    "ALTER TABLE committee_consensus ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE committee_consensus ADD COLUMN strategy_version TEXT",
    "ALTER TABLE committee_reviews ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE committee_reviews ADD COLUMN strategy_version TEXT",
    "ALTER TABLE trade_feedback ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE trade_feedback ADD COLUMN strategy_version TEXT",
    "ALTER TABLE sim_trades ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE sim_trades ADD COLUMN strategy_version TEXT",
    "ALTER TABLE auto_reviews ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE auto_reviews ADD COLUMN strategy_version TEXT",
    "ALTER TABLE meeting_records ADD COLUMN snapshot_id TEXT",
    "ALTER TABLE meeting_records ADD COLUMN strategy_version TEXT",
    "CREATE INDEX IF NOT EXISTS idx_meeting_records_snapshot_binding ON meeting_records(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_committee_reviews_snapshot_binding "
    "ON committee_reviews(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_trade_feedback_snapshot_binding ON trade_feedback(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_sim_trades_snapshot_binding ON sim_trades(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_auto_reviews_snapshot_binding ON auto_reviews(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_macro_snapshot_binding ON macro_strategies(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_strategic_snapshot_binding ON strategic_plans(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_tactical_snapshot_binding ON tactical_plans(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_execution_snapshot_binding ON execution_plans(snapshot_id, strategy_version)",
    "CREATE INDEX IF NOT EXISTS idx_consensus_snapshot_binding ON committee_consensus(snapshot_id, strategy_version)",
    # ── Phase 1.1: sim_trades 持久化已实现盈亏（卖出结算），供绩效/回测/胜率真实计算 ──
    "ALTER TABLE sim_trades ADD COLUMN realized_pnl REAL",
    # ── Phase 2.5: sim_account 记录历史权益峰值，供账户级回撤熔断 ──
    "ALTER TABLE sim_account ADD COLUMN peak_equity REAL DEFAULT 0",
    # ── VIP 账户排序：默认账户继续做兼容桶，真实账户按 sort_order 排序 ──
    "ALTER TABLE vip_accounts ADD COLUMN sort_order INTEGER DEFAULT 0",
    # ── 反向分析归属：记录"从哪条正向分析记录发起"，使每条记录有独立的反向分析列表 ──
    "ALTER TABLE reverse_analyses ADD COLUMN owner_analysis_id TEXT DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS idx_reverse_owner ON reverse_analyses(owner_analysis_id, market, user_id)",
    # ── 自动更新配置：每用户"总开关+分类开关+陈旧阈值"。复合主键 (key,user_id) 保证 per-user 隔离 ──
    """CREATE TABLE IF NOT EXISTS auto_update_config (
        key     TEXT NOT NULL,
        value   TEXT NOT NULL,
        user_id TEXT DEFAULT '',
        PRIMARY KEY (key, user_id)
    )""",
    # ── Provider 模型/base_url 用户级覆盖（单一真源）：内置与自定义 provider 的默认模型可编辑，去除全系统写死模型 ──
    """CREATE TABLE IF NOT EXISTS provider_configs (
        id            TEXT PRIMARY KEY,
        user_id       TEXT DEFAULT '',
        provider_id   TEXT NOT NULL,
        default_model TEXT DEFAULT '',
        base_url      TEXT DEFAULT '',
        display_name  TEXT DEFAULT '',
        is_primary    INTEGER DEFAULT 0,
        tier          TEXT DEFAULT '',
        updated_at    TEXT,
        UNIQUE(provider_id, user_id)
    )""",
    # 老库补列：内置 provider 也可编辑显示名称，与自定义端点一致
    "ALTER TABLE provider_configs ADD COLUMN display_name TEXT DEFAULT ''",
    # 老库补列：主模型（顶栏「设为主要」）改为**用户级**落此表，退役全局 custom_providers.is_primary
    "ALTER TABLE provider_configs ADD COLUMN is_primary INTEGER DEFAULT 0",
    # 老库补列：付费类型（免费/付费）用户级——用户自定档，压过 health._PROVIDER_TIER 静态表；欠费自动翻付费
    "ALTER TABLE provider_configs ADD COLUMN tier TEXT DEFAULT ''",
    # ── DataHub 数据源用量统计（全局表，无 user_id）：按 日期×源×能力×市场 累加调用/成功/失败/延迟/行数 ──
    """CREATE TABLE IF NOT EXISTS datasource_stats (
        date        TEXT NOT NULL,
        source      TEXT NOT NULL,
        capability  TEXT NOT NULL,
        market      TEXT NOT NULL,
        calls       INTEGER DEFAULT 0,
        ok          INTEGER DEFAULT 0,
        fail        INTEGER DEFAULT 0,
        latency_sum REAL DEFAULT 0,
        rows        INTEGER DEFAULT 0,
        last_error  TEXT DEFAULT '',
        updated_at  TEXT,
        UNIQUE(date, source, capability, market)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ds_stats_date ON datasource_stats(date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ds_stats_source ON datasource_stats(source, date DESC)",
    # ── AI 模型调用遥测（智能调度 Phase 0 地基）：按 日期×用户×provider×model×角色 聚合
    #    calls/ok/fail/延迟/末次原因。聚合而非 per-call 追加 → 避开高频写 _write_lock 压力，
    #    日粒度足够画长期表现曲线。喂养 Phase 1 的 rank_candidates 健康度/速度维度。──
    """CREATE TABLE IF NOT EXISTS model_call_stats (
        date         TEXT NOT NULL,
        user_id      TEXT DEFAULT '',
        provider     TEXT NOT NULL,
        model        TEXT NOT NULL,
        role_context TEXT DEFAULT '',
        calls        INTEGER DEFAULT 0,
        ok           INTEGER DEFAULT 0,
        fail         INTEGER DEFAULT 0,
        latency_sum  REAL DEFAULT 0,
        last_reason  TEXT DEFAULT '',
        updated_at   TEXT,
        UNIQUE(date, user_id, provider, model, role_context)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_model_calls_date ON model_call_stats(date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_model_calls_pm ON model_call_stats(provider, model, date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_model_calls_user ON model_call_stats(user_id, date DESC)",
    # ── 模型调度策略（Phase 2）：按用户存偏好；role_key='' 为全局默认，非空为角色覆盖 ──
    """CREATE TABLE IF NOT EXISTS ai_routing_policy (
        user_id      TEXT DEFAULT '',
        role_key     TEXT DEFAULT '',
        prefer_tier  TEXT DEFAULT 'auto',      -- auto | free | paid
        optimize_for TEXT DEFAULT 'balanced',  -- balanced | quality | price
        updated_at   TEXT,
        UNIQUE(user_id, role_key)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_routing_policy_user ON ai_routing_policy(user_id)",
    # 实时操作日志（按用户；自动更新/用户操作/错误；保留 ≥30 天，由清理 job 修剪）
    """CREATE TABLE IF NOT EXISTS operation_log (
        id          TEXT PRIMARY KEY,
        user_id     TEXT DEFAULT '',
        ts          TEXT NOT NULL,
        category    TEXT DEFAULT 'user_action',    -- auto_update | user_action | error
        title       TEXT NOT NULL,                 -- 白话标题
        detail      TEXT DEFAULT '',               -- 白话详情
        result      TEXT DEFAULT 'success',        -- success | partial | fail
        market      TEXT DEFAULT '',
        meta_json   TEXT DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_oplog_user_ts ON operation_log(user_id, ts DESC)",
    # 翻译缓存（全局复用；key = md5(源文+目标语言)，新闻中英对照等按需翻译后缓存，避免重复花钱）
    """CREATE TABLE IF NOT EXISTS translation_cache (
        cache_key   TEXT PRIMARY KEY,
        target      TEXT NOT NULL,
        source_text TEXT NOT NULL,
        translated  TEXT NOT NULL,
        created_at  TEXT NOT NULL
    )""",
    # 阶段2 公共信息层：把既有每用户的客观市场数据折叠进共享桶 user_id='__shared__'。
    # 单行表(UNIQUE 已排除 user_id，无冲突)——直接重贴标签；company_profiles(PK 含 user_id，
    # 每用户一份)在 _migrate_shared_company_profiles() 里按 ticker 保留最新一条后再折叠。幂等。
    "UPDATE market_snapshots     SET user_id='__shared__' WHERE user_id!='__shared__'",
    "UPDATE sec_filings          SET user_id='__shared__' WHERE user_id!='__shared__'",
    "UPDATE insider_trades       SET user_id='__shared__' WHERE user_id!='__shared__'",
    "UPDATE institutional_holders SET user_id='__shared__' WHERE user_id!='__shared__'",
    "UPDATE analyst_ratings      SET user_id='__shared__' WHERE user_id!='__shared__'",
    "CREATE INDEX IF NOT EXISTS idx_snapshots_shared ON market_snapshots(user_id, ticker, date DESC)",
    # ── VIP 规范组合模型 + 报告（老库补建；新库已在 CREATE_TABLES 建全）──
    """CREATE TABLE IF NOT EXISTS instruments (
        id TEXT PRIMARY KEY, symbol TEXT NOT NULL,
        instrument_type TEXT NOT NULL DEFAULT 'stock'
            CHECK(instrument_type IN ('stock','etf','fund','bond','cash','option','future','structured')),
        name TEXT DEFAULT '', currency TEXT NOT NULL DEFAULT 'USD', exchange TEXT DEFAULT '',
        isin TEXT DEFAULT '', underlying TEXT DEFAULT '',
        option_type TEXT DEFAULT '' CHECK(option_type IN ('','call','put')),
        strike REAL DEFAULT 0, expiry TEXT DEFAULT '', multiplier REAL DEFAULT 1, extra TEXT DEFAULT '{}',
        source_doc_id TEXT DEFAULT '', source_page INTEGER DEFAULT 0,
        confidence REAL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
        created_at TEXT NOT NULL, updated_at TEXT DEFAULT '',
        user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
        UNIQUE(user_id, market, symbol, instrument_type, expiry, strike, option_type)
    )""",
    """CREATE TABLE IF NOT EXISTS positions (
        id TEXT PRIMARY KEY, instrument_id TEXT NOT NULL, account_ref TEXT DEFAULT '',
        as_of_date TEXT NOT NULL, quantity REAL NOT NULL DEFAULT 0, avg_cost REAL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'USD', market_price REAL DEFAULT 0, market_value REAL DEFAULT 0,
        fx_rate REAL DEFAULT 1.0, market_value_base REAL DEFAULT 0, cost_basis REAL DEFAULT 0,
        unrealized_pnl REAL DEFAULT 0, weight_pct REAL DEFAULT 0,
        source_doc_id TEXT DEFAULT '', source_page INTEGER DEFAULT 0,
        confidence REAL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
        created_at TEXT NOT NULL, user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
        UNIQUE(user_id, market, account_ref, instrument_id, as_of_date),
        FOREIGN KEY(instrument_id) REFERENCES instruments(id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS transactions (
        id TEXT PRIMARY KEY, instrument_id TEXT DEFAULT '', account_ref TEXT DEFAULT '',
        txn_type TEXT NOT NULL CHECK(txn_type IN
            ('buy','sell','dividend','interest','fee','tax','deposit','withdrawal','split',
             'transfer_in','transfer_out','opt_exercise','opt_assign','opt_expire')),
        trade_date TEXT NOT NULL, settle_date TEXT DEFAULT '', quantity REAL DEFAULT 0, price REAL DEFAULT 0,
        gross_amount REAL DEFAULT 0, fee REAL DEFAULT 0, tax REAL DEFAULT 0, net_amount REAL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'USD', fx_rate REAL DEFAULT 1.0, external_id TEXT DEFAULT '',
        description TEXT DEFAULT '', source_doc_id TEXT DEFAULT '', source_page INTEGER DEFAULT 0,
        confidence REAL DEFAULT 1.0 CHECK(confidence BETWEEN 0 AND 1),
        created_at TEXT NOT NULL, user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
        UNIQUE(user_id, market, account_ref, external_id),
        FOREIGN KEY(instrument_id) REFERENCES instruments(id) ON DELETE SET NULL
    )""",
    """CREATE TABLE IF NOT EXISTS vip_reports (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'periodic' CHECK(kind IN ('periodic','alert','import_snapshot')),
        period TEXT DEFAULT '', report_md TEXT DEFAULT '', payload_json TEXT DEFAULT '{}',
        alert_key TEXT DEFAULT '', created_at TEXT NOT NULL,
        user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock'
    )""",
    """CREATE TABLE IF NOT EXISTS vip_derivative_terms (
        id TEXT PRIMARY KEY,
        source_file_name TEXT DEFAULT '', source_file_hash TEXT DEFAULT '', broker TEXT DEFAULT '',
        product_family TEXT DEFAULT '', underlying_symbol TEXT DEFAULT '', currency TEXT DEFAULT 'USD',
        terms_json TEXT DEFAULT '{}', rationale_ref TEXT DEFAULT '', is_indicative INTEGER DEFAULT 0,
        created_at TEXT NOT NULL, user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
        UNIQUE(user_id, market, source_file_hash, product_family, underlying_symbol)
    )""",
    """CREATE TABLE IF NOT EXISTS vip_imports (
        id TEXT PRIMARY KEY,
        file_name TEXT DEFAULT '', file_hash TEXT DEFAULT '', file_type TEXT DEFAULT '',
        detected_kind TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'imported' CHECK(status IN ('imported','duplicate','rejected','unparseable')),
        summary TEXT DEFAULT '', key_metrics_json TEXT DEFAULT '{}', reason TEXT DEFAULT '',
        created_at TEXT NOT NULL, user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
        UNIQUE(user_id, market, file_hash)
    )""",
    """CREATE TABLE IF NOT EXISTS chat_sessions (
        id TEXT PRIMARY KEY, title TEXT DEFAULT '', summary TEXT DEFAULT '',
        summarized_upto TEXT DEFAULT '', msg_count INTEGER DEFAULT 0,
        status TEXT DEFAULT 'active' CHECK(status IN ('active','archived')),
        created_at TEXT NOT NULL, updated_at TEXT DEFAULT '',
        user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock'
    )""",
    """CREATE TABLE IF NOT EXISTS chat_messages (
        id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('user','assistant','tool')),
        content TEXT DEFAULT '', tool_calls TEXT DEFAULT '[]', tool_name TEXT DEFAULT '',
        provider TEXT DEFAULT '', model TEXT DEFAULT '',
        in_tokens INTEGER DEFAULT 0, out_tokens INTEGER DEFAULT 0, fail_reason TEXT DEFAULT '',
        created_at TEXT NOT NULL, user_id TEXT DEFAULT '', market TEXT DEFAULT 'us_stock',
        FOREIGN KEY(session_id) REFERENCES chat_sessions(id) ON DELETE CASCADE
    )""",
    "CREATE INDEX IF NOT EXISTS idx_instruments_symbol   ON instruments(user_id, market, symbol)",
    "CREATE INDEX IF NOT EXISTS idx_positions_asof       ON positions(user_id, market, account_ref, as_of_date)",
    "CREATE INDEX IF NOT EXISTS idx_positions_instrument ON positions(instrument_id)",
    "CREATE INDEX IF NOT EXISTS idx_transactions_date    ON transactions(user_id, market, account_ref, trade_date)",
    "CREATE INDEX IF NOT EXISTS idx_transactions_instr   ON transactions(instrument_id, trade_date)",
    "CREATE INDEX IF NOT EXISTS idx_vip_reports_user     ON vip_reports(user_id, market, kind, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_vip_deriv_user       ON vip_derivative_terms(user_id, market, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_vip_imports_user     ON vip_imports(user_id, market, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_chat_sessions_user_market ON chat_sessions(user_id, market, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_session     ON chat_messages(session_id, created_at)",
    # ── VIP 每日系统推算（待校准）：与月结单真值层 positions 物理隔离，只在读时叠加，不进决策 ──
    #    每日按最新收盘价重估股票市值(kind='stock_mtm')、按条款逐日重放衍生品(kind='deriv_accum')、
    #    到期结算(kind='deriv_settle')；status 从 pending → 有新结算单后 calibrated/flagged。
    """CREATE TABLE IF NOT EXISTS vip_projections (
        id                TEXT PRIMARY KEY,
        account_ref       TEXT DEFAULT '',
        as_of_date        TEXT NOT NULL,
        kind              TEXT NOT NULL DEFAULT 'stock_mtm'
                          CHECK(kind IN ('stock_mtm','deriv_accum','deriv_settle')),
        ticker            TEXT DEFAULT '',
        lot_key           TEXT DEFAULT '',       -- 同标的多笔头寸判别键，避免野村双 ORCL 逐日推算折叠
        quantity          REAL DEFAULT 0,
        market_value_base REAL DEFAULT 0,
        unrealized_pnl    REAL DEFAULT 0,
        basis_json        TEXT DEFAULT '{}',     -- 推算依据：用了哪天收盘价/哪份条款/路径假设
        status            TEXT NOT NULL DEFAULT 'pending'
                          CHECK(status IN ('pending','calibrated','flagged')),
        confidence        REAL DEFAULT 0.5 CHECK(confidence BETWEEN 0 AND 1),
        calibrated_by_doc_id TEXT DEFAULT '',
        calib_diff_pct    REAL,
        created_at        TEXT NOT NULL,
        updated_at        TEXT DEFAULT '',
        user_id           TEXT DEFAULT '',
        market            TEXT DEFAULT 'us_stock',
        UNIQUE(user_id, market, account_ref, as_of_date, kind, ticker, lot_key)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vip_proj_acct ON vip_projections(user_id, market, account_ref, as_of_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_vip_proj_status ON vip_projections(user_id, market, status)",
    # ── VIP 账户日志：逐条记录自动推算/校准/异常/结算，镜像 operation_log 模式，供账户日志窗口渲染 ──
    """CREATE TABLE IF NOT EXISTS vip_account_log (
        id           TEXT PRIMARY KEY,
        account_ref  TEXT DEFAULT '',
        ts           TEXT NOT NULL,
        event_type   TEXT NOT NULL DEFAULT 'projection'
                     CHECK(event_type IN ('projection','calibration','anomaly','settlement')),
        title        TEXT NOT NULL,                 -- 白话标题
        detail       TEXT DEFAULT '',               -- 白话详情
        severity     TEXT DEFAULT 'info' CHECK(severity IN ('info','warn','alert')),
        payload_json TEXT DEFAULT '{}',             -- 推算值/校准值/偏差等结构化数据
        user_id      TEXT DEFAULT '',
        market       TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vip_acct_log ON vip_account_log(user_id, market, account_ref, ts DESC)",
    # ── VIP 顾问决策（Phase B）：独立于决策中心 L1-L3 模拟盘的账户级建议层。──
    #    吃 dossier+纲领+L1宏观(只读)+衍生品敞口 → 投委会4persona评审 → 每仓 减/持/加+理由+风险。
    #    只出建议、不下单、不写 sim_* 表；result_json 存整份结构化建议 + 委员意见。
    """CREATE TABLE IF NOT EXISTS vip_advisory (
        id           TEXT PRIMARY KEY,
        account_ref  TEXT DEFAULT '',
        result_json  TEXT DEFAULT '{}',
        provider     TEXT DEFAULT '',
        model        TEXT DEFAULT '',
        created_at   TEXT NOT NULL,
        user_id      TEXT DEFAULT '',
        market       TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vip_advisory_acct ON vip_advisory(user_id, market, account_ref, created_at DESC)",
    # ── VIP 个性化荐新（Phase C）：从观察池挑「尚未持有」的候选给 建仓/关注/规避 建议，与 advisory 互补。──
    #    吃 dossier+纲领+L1宏观 + 候选池(list_all 去已持/纲领排除/取综合分前 N) → 投委会4persona评审。
    #    只出建议、不下单、不写 sim_* 表；与 vip_advisory 同形 → getter 复用 _filtered 查询。
    """CREATE TABLE IF NOT EXISTS vip_recommendations (
        id           TEXT PRIMARY KEY,
        account_ref  TEXT DEFAULT '',
        result_json  TEXT DEFAULT '{}',
        provider     TEXT DEFAULT '',
        model        TEXT DEFAULT '',
        created_at   TEXT NOT NULL,
        user_id      TEXT DEFAULT '',
        market       TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vip_recommend_acct ON vip_recommendations(user_id, market, account_ref, created_at DESC)",
    # ── VIP 顾问·反思式策略复盘（Phase 5c）：顾问对自身历史策略阶段性检讨 → 修正 → 沉淀经验卡片。──
    #    区别于「复盘对错」的个股二值台账：这里是组合层的自我检讨叙事（critique/correction）+ 卡片闭环。
    #    horizon 预留 portfolio(中周期,本切片)/macro(长)/ticker(短)；卡片走 experience_cards scope='vip_portfolio'。
    """CREATE TABLE IF NOT EXISTS vip_strategy_reviews (
        id           TEXT PRIMARY KEY,
        account_ref  TEXT DEFAULT '',
        horizon      TEXT DEFAULT 'portfolio',
        period       TEXT DEFAULT '',
        critique     TEXT DEFAULT '',
        correction   TEXT DEFAULT '',
        result_json  TEXT DEFAULT '{}',
        provider     TEXT DEFAULT '',
        model        TEXT DEFAULT '',
        created_at   TEXT NOT NULL,
        user_id      TEXT DEFAULT '',
        market       TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vip_strategy_review_acct "
    "ON vip_strategy_reviews(user_id, market, account_ref, horizon, created_at DESC)",
    # ── VIP 子账户已用贷款/负债（结单口径，统一美元）：总览与账户视图第四栏「贷款」数据源 ──
    "ALTER TABLE sim_account ADD COLUMN loan_balance REAL DEFAULT 0",
    # ── VIP 衍生品：产品介绍/推介稿标记（非成交持仓）；读路径一律 is_indicative=0 过滤，不计入持仓/报告 ──
    "ALTER TABLE vip_derivative_terms ADD COLUMN is_indicative INTEGER DEFAULT 0",
    # ── P0-B（N-2）：执行失败留痕计数 + 最后错误。此前失败计划回滚成 pending 后「看起来从没跑过」，
    #    无计数字段 → 分不清「还没轮到他」和「已经失败 10 次」，pending 永久堆积无人收尸。
    "ALTER TABLE execution_plans ADD COLUMN attempt_count INTEGER DEFAULT 0",
    "ALTER TABLE execution_plans ADD COLUMN last_error TEXT DEFAULT ''",
    # ── 转发银行邮件解读管道（管理员专用）：解读记录 + 正文交易待确认队列 ──
    """CREATE TABLE IF NOT EXISTS mail_ingest_log (
        id               TEXT PRIMARY KEY,
        msgid            TEXT NOT NULL UNIQUE,
        sender           TEXT DEFAULT '',
        summary          TEXT DEFAULT '',
        n_body_txn       INTEGER DEFAULT 0,
        attachments_json TEXT DEFAULT '[]',
        status           TEXT NOT NULL DEFAULT 'processed'
                         CHECK(status IN ('processed','rejected','error')),
        reason           TEXT DEFAULT '',
        created_at       TEXT NOT NULL,
        user_id          TEXT DEFAULT '',
        market           TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_mail_ingest_created ON mail_ingest_log(user_id, market, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS vip_mail_confirm_pending (
        id          TEXT PRIMARY KEY,
        msgid       TEXT DEFAULT '',
        account_ref TEXT DEFAULT '',
        txn_json    TEXT NOT NULL DEFAULT '{}',
        status      TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending','confirmed','rejected')),
        created_at  TEXT NOT NULL,
        user_id     TEXT DEFAULT '',
        market      TEXT DEFAULT 'us_stock'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_mail_pending_status ON vip_mail_confirm_pending(user_id, market, status, created_at DESC)",
    # 论坛长期记忆（P3·#6 自述备忘）：每板每角色一行，第一人称长期立场，节流蒸馏、注入摘要。
    # 非 A×B 观点矩阵——每行都是角色对「自己」的自述，其他角色只是读它、不代写（见方案 P3）。
    """CREATE TABLE IF NOT EXISTS forum_memory (
        user_id    TEXT NOT NULL,
        role_key   TEXT NOT NULL,
        stance     TEXT DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, role_key)
    )""",
    # 决策台账对账：drift_pct 记录「本轮本该收窄多少 vs 实际收窄多少」的偏差。
    # equity_change_pct 只说变了多少，不知道 L2 目标是多少；drift 才能断言"该动的没动"。
    "ALTER TABLE decision_runs ADD COLUMN drift_pct REAL",
]


# ── P0-③ FTS5 全文检索：experience_cards 外部内容(external content)全文索引 + 三触发器同步 ──
#   tokenize='trigram'：sqlite 内置、无需中文分词器；但 trigram 固有下限＝查询 **≥3 字符**才可命中
#   （2 字中文关键词如「瓶颈」无法匹配，见 store_research.search_cards 的说明与升级路径）。
#   *不* 放进 MIGRATIONS 自动循环：无 fts5 的 sqlite 构建会让虚表创建失败，但 3 个触发器经 sqlite
#   「延迟解析」仍会建成；此后每次 INSERT experience_cards 触发器写不存在的 _fts 表 → 卡片插入直接崩。
#   故统一由 store._migrate_experience_cards_fts「先建虚表，失败即整体跳过」保证绝不留悬空触发器。
EXPERIENCE_CARDS_FTS_TABLE = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS experience_cards_fts USING fts5("
    "title, content, user_id UNINDEXED, market UNINDEXED, "
    "content='experience_cards', content_rowid='rowid', tokenize='trigram')"
)
EXPERIENCE_CARDS_FTS_TRIGGERS = [
    """CREATE TRIGGER IF NOT EXISTS experience_cards_fts_ai AFTER INSERT ON experience_cards BEGIN
        INSERT INTO experience_cards_fts(rowid, title, content, user_id, market)
        VALUES (new.rowid, new.title, new.content, new.user_id, new.market);
    END""",
    """CREATE TRIGGER IF NOT EXISTS experience_cards_fts_ad AFTER DELETE ON experience_cards BEGIN
        INSERT INTO experience_cards_fts(experience_cards_fts, rowid, title, content, user_id, market)
        VALUES ('delete', old.rowid, old.title, old.content, old.user_id, old.market);
    END""",
    """CREATE TRIGGER IF NOT EXISTS experience_cards_fts_au AFTER UPDATE ON experience_cards BEGIN
        INSERT INTO experience_cards_fts(experience_cards_fts, rowid, title, content, user_id, market)
        VALUES ('delete', old.rowid, old.title, old.content, old.user_id, old.market);
        INSERT INTO experience_cards_fts(rowid, title, content, user_id, market)
        VALUES (new.rowid, new.title, new.content, new.user_id, new.market);
    END""",
]
