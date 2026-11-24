"""scheduler 单元测试。

覆盖调度器初始化/关闭、价格更新按市场过滤、每日扫描的差异化管道调用。
APScheduler 为可选依赖，未安装时自动跳过。
"""

from unittest.mock import AsyncMock, patch

import pytest

from bottleneck_hunter.watchlist.store import WatchlistStore

# APScheduler 可能未安装 — 标记跳过条件
try:
    import apscheduler  # noqa: F401  仅探测可用性
    _HAS_APSCHEDULER = True
except ImportError:
    _HAS_APSCHEDULER = False

skip_no_apscheduler = pytest.mark.skipif(
    not _HAS_APSCHEDULER,
    reason="apscheduler 未安装",
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    """创建临时 WatchlistStore 并添加 2 只美股 + 1 只 A 股。"""
    s = WatchlistStore(tmp_path / "test.db")
    s.add({"ticker": "AAPL", "company_name": "Apple", "market": "us_stock", "tier": "focus"})
    s.add({"ticker": "MSFT", "company_name": "Microsoft", "market": "us_stock", "tier": "focus"})
    s.add({"ticker": "SH600519", "company_name": "贵州茅台", "market": "a_stock", "tier": "track"})
    return s


@pytest.fixture(autouse=True)
def _reset_scheduler_globals():
    """每个测试前后重置 scheduler 模块的全局变量，避免测试间污染。"""
    import bottleneck_hunter.watchlist.scheduler as sched_mod
    sched_mod._scheduler = None
    sched_mod._wl_store = None
    sched_mod._budget = None
    yield
    sched_mod._scheduler = None
    sched_mod._wl_store = None
    sched_mod._budget = None


# ---------------------------------------------------------------------------
# TestSchedulerInit — 调度器初始化与关闭
# ---------------------------------------------------------------------------

class TestSchedulerInit:
    """测试 init_scheduler / shutdown_scheduler / get_job_statuses。"""

    @skip_no_apscheduler
    async def test_init_creates_all_jobs(self, store):
        """init_scheduler 后应注册 _JOB_SPECS 全部任务 + oplog_prune 维护任务。"""
        from bottleneck_hunter.watchlist.scheduler import (
            _JOB_SPECS,
            get_job_statuses,
            init_scheduler,
        )

        scheduler = init_scheduler(store)
        assert scheduler is not None

        # 需要 start(paused=True) 才能让 next_run_time 可访问
        # （APScheduler 在 start 前不分配 next_run_time slot）
        scheduler.start(paused=True)
        try:
            jobs = get_job_statuses()
            # 期望集合直接从 _JOB_SPECS 派生（+固定维护任务 oplog_prune），加新任务不用改测试
            expected_ids = {spec[0] for spec in _JOB_SPECS} | {"oplog_prune"}
            assert len(jobs) == len(expected_ids)
            actual_ids = {j["id"] for j in jobs}
            assert actual_ids == expected_ids
        finally:
            scheduler.shutdown(wait=False)

    @skip_no_apscheduler
    async def test_shutdown_cleans_up(self, store):
        """shutdown_scheduler 后 get_job_statuses 应返回空列表。"""
        from bottleneck_hunter.watchlist.scheduler import (
            _JOB_SPECS,
            get_job_statuses,
            init_scheduler,
            shutdown_scheduler,
        )

        scheduler = init_scheduler(store)
        scheduler.start(paused=True)
        # 关闭之前确认有 job
        assert len(get_job_statuses()) == len(_JOB_SPECS) + 1

        shutdown_scheduler()
        # 关闭之后应为空
        assert get_job_statuses() == []


# ---------------------------------------------------------------------------
# TestJobDispatching — 任务调度的市场过滤与管道调用
# ---------------------------------------------------------------------------

class TestJobDispatching:
    """测试 job_price_update / job_daily_scan 的市场过滤逻辑。"""

    async def test_price_update_filters_by_market(self, store):
        """job_price_update(market="us_stock") 只传美股 ticker。"""
        from bottleneck_hunter.watchlist.scheduler import (
            init_scheduler,
            job_price_update,
        )

        init_scheduler(store)

        # scheduler 内部 lazy import: from ...price_pipeline import fetch_price_batch
        # patch 被导入模块的函数，让 lazy import 拿到 mock
        with patch(
            "bottleneck_hunter.watchlist.price_pipeline.fetch_price_batch",
            new_callable=AsyncMock,
            return_value={"AAPL": "ok", "MSFT": "ok"},
        ) as mock_fetch:
            results = await job_price_update(market="us_stock")

        # 现在有两次调用：A 基准指数单独深抓(days=1000) + 观察池主价格拉取。
        # 市场过滤断言只针对主价格调用（不带 days 的那次）。
        main_calls = [c for c in mock_fetch.call_args_list if "days" not in c.kwargs]
        assert len(main_calls) == 1
        tickers_arg = main_calls[0][0][0]  # 主调用的第一个位置参数
        assert "AAPL" in tickers_arg
        assert "MSFT" in tickers_arg
        assert "SH600519" not in tickers_arg
        # A: 基准指数(^GSPC)单独深抓、走同一 market 桶，供 VIP 净值对照/回测基准对齐
        bench_calls = [c for c in mock_fetch.call_args_list if "days" in c.kwargs]
        assert all(c.kwargs["days"] == 1000 for c in bench_calls)
        assert bench_calls[0][0][0] == ["^GSPC"]
        # 指数抓不到（mock 未落库）→ 代理 ETF(SPY) 回填基准
        assert [c[0][0] for c in bench_calls[1:]] == [["SPY"]]

    async def test_daily_scan_astock_skips_sec(self, store):
        """job_daily_scan(market="a_stock") 不调用 SEC 和 Options 管道。"""
        from bottleneck_hunter.watchlist.scheduler import (
            init_scheduler,
            job_daily_scan,
        )

        init_scheduler(store)

        with patch(
            "bottleneck_hunter.watchlist.news_pipeline.fetch_news_batch",
            new_callable=AsyncMock,
            return_value={"SH600519": 3},
        ) as mock_news, patch(
            "bottleneck_hunter.watchlist.news_pipeline.refresh_market_news",
            new_callable=AsyncMock, return_value=0,
        ), patch(
            "bottleneck_hunter.watchlist.sec_pipeline.fetch_sec_batch",
            new_callable=AsyncMock,
        ) as mock_sec, patch(
            "bottleneck_hunter.watchlist.options_pipeline.fetch_options_batch",
            new_callable=AsyncMock,
        ) as mock_options:
            results = await job_daily_scan(market="a_stock")

        # A 股不调用 SEC 和 Options
        mock_sec.assert_not_called()
        mock_options.assert_not_called()

    async def test_daily_scan_us_includes_all(self, store):
        """job_daily_scan(market="us_stock") 调用 news + sec + options。"""
        from bottleneck_hunter.watchlist.scheduler import (
            init_scheduler,
            job_daily_scan,
        )

        init_scheduler(store)

        with patch(
            "bottleneck_hunter.watchlist.news_pipeline.fetch_news_batch",
            new_callable=AsyncMock,
            return_value={"AAPL": 5, "MSFT": 3},
        ) as mock_news, patch(
            "bottleneck_hunter.watchlist.news_pipeline.refresh_market_news",
            new_callable=AsyncMock, return_value=0,
        ), patch(
            "bottleneck_hunter.watchlist.sec_pipeline.fetch_sec_batch",
            new_callable=AsyncMock,
            return_value={"AAPL": {"filings": 2}, "MSFT": {"filings": 1}},
        ) as mock_sec, patch(
            "bottleneck_hunter.watchlist.options_pipeline.fetch_options_batch",
            new_callable=AsyncMock,
            return_value={"AAPL": "ok", "MSFT": "ok"},
        ) as mock_options:
            results = await job_daily_scan(market="us_stock")

        # 美股：全局段调 news+sec，每用户段(keyed_data)调 options
        mock_news.assert_called_once()
        mock_sec.assert_called_once()
        mock_options.assert_called_once()

        # 全局段结果含 news + sec（options 在每用户段，不并入全局 results）
        assert "news" in results
        assert "sec" in results


class TestManualRefreshMarketScope:
    """run_manual_refresh 按市场收敛：刷新 A股 不触发美股专属数据源（SEC/期权/机构）。"""

    async def test_a_stock_refresh_skips_sec(self, store):
        import json as _json

        from bottleneck_hunter.watchlist.scheduler import run_manual_refresh
        steps = []
        with patch("bottleneck_hunter.watchlist.price_pipeline.fetch_price_batch",
                   new_callable=AsyncMock, return_value={}), \
             patch("bottleneck_hunter.watchlist.news_pipeline.fetch_news_batch",
                   new_callable=AsyncMock, return_value={}), \
             patch("bottleneck_hunter.watchlist.sec_pipeline.fetch_sec_batch",
                   new_callable=AsyncMock, return_value={}) as msec, \
             patch("bottleneck_hunter.watchlist.notice_pipeline.fetch_notice_batch",
                   new_callable=AsyncMock, return_value={}) as mnotice:
            async for ev in run_manual_refresh(user_store=store, market="a_stock"):
                if ev["event"] == "step_start":
                    steps.append(_json.loads(ev["data"])["step"])
        assert "sec" not in steps and "options" not in steps and "institutional" not in steps
        assert not msec.called                 # 刷新 A股 绝不碰 SEC
        assert mnotice.called                  # A股应查公告

    async def test_us_stock_refresh_runs_sec(self, store):
        import json as _json

        from bottleneck_hunter.watchlist.scheduler import run_manual_refresh
        steps = []
        with patch("bottleneck_hunter.watchlist.price_pipeline.fetch_price_batch",
                   new_callable=AsyncMock, return_value={}), \
             patch("bottleneck_hunter.watchlist.news_pipeline.fetch_news_batch",
                   new_callable=AsyncMock, return_value={}), \
             patch("bottleneck_hunter.watchlist.sec_pipeline.fetch_sec_batch",
                   new_callable=AsyncMock, return_value={}) as msec, \
             patch("bottleneck_hunter.watchlist.options_pipeline.fetch_options_batch",
                   new_callable=AsyncMock, return_value={}), \
             patch("bottleneck_hunter.watchlist.institutional_pipeline.fetch_institutional_batch",
                   new_callable=AsyncMock, return_value={}), \
             patch("bottleneck_hunter.watchlist.institutional_pipeline.fetch_analyst_batch",
                   new_callable=AsyncMock, return_value={}):
            async for ev in run_manual_refresh(user_store=store, market="us_stock"):
                if ev["event"] == "step_start":
                    steps.append(_json.loads(ev["data"])["step"])
        assert "sec" in steps and msec.called   # 美股仍查 SEC
        assert "notice" not in steps            # 美股不查 A股公告


# ── 数据源健康分（2026-11）：连续失败进冷却，"低延迟但返回空"的源不再反复被选中 ──

class TestSourceHealth:
    def test_failure_lowers_score_and_demotes_in_order(self):
        """失败只影响排序、不跳过——连续异常的跳过归 DataHub 熔断器，
        两套机制并存时弱的会被强的吃掉（曾在第 3 次失败就让熔断器永远到不了阈值）。"""
        from bottleneck_hunter.data_provider import scheduler as sch

        sch._reset_for_test()
        assert sch.order([("a", 1), ("b", 1)]) == ["a", "b"]
        for _ in range(3):
            sch.record_source_failure("a")
        assert sch.source_score("a") == 0.125
        # 仍在候选里（不跳过），但已沉到 b 之后
        assert sch.order([("a", 1), ("b", 1)]) == ["b", "a"]
        sch._reset_for_test()

    def test_success_recovers_score(self):
        from bottleneck_hunter.data_provider import scheduler as sch

        sch._reset_for_test()
        sch.record_source_failure("a")
        assert sch.source_score("a") == 0.5
        sch.record_source_success("a")
        assert sch.source_score("a") == 0.7
        sch._reset_for_test()

    def test_score_is_bounded(self):
        from bottleneck_hunter.data_provider import scheduler as sch

        sch._reset_for_test()
        for _ in range(20):
            sch.record_source_failure("s")
        assert sch.source_score("s") == sch._SCORE_FLOOR
        for _ in range(20):
            sch.record_source_success("s")
        assert sch.source_score("s") == 1.0
        sch._reset_for_test()

    def test_quota_latch_still_skips(self):
        """额度闩锁与健康分正交：前者是真跳过，后者只调排序。"""
        from bottleneck_hunter.data_provider import scheduler as sch

        sch._reset_for_test()
        sch.latch_until_tomorrow("q")
        assert sch.order([("q", 1), ("b", 1)]) == ["b"]
        sch._reset_for_test()


# ── 开市补执行 pending（2026-11）─────────────────────────────
# 病史：决策任务固定在 18:30/19:30 北京跑，两市那时都已闭市，「闭市不成交」守卫把待确认计划
# 全部保留；而没有任何任务在开市后把它们推出去 → 11-17~11-24 七个交易日零成交。
# 修法：复用 hourly 的挂单轮询骨架（已有开市判断）在开市时段补执行 pending。

@pytest.mark.asyncio
async def test_poll_job_drains_pending_when_market_open(monkeypatch):
    from unittest.mock import MagicMock

    import bottleneck_hunter.watchlist.scheduler as sch
    from bottleneck_hunter.watchlist import auto_execute as ae

    store = MagicMock()
    mstore = MagicMock()
    mstore.get_pending_executions.return_value = [{"id": "p1"}]
    store.for_market.return_value = mstore
    store.get_resting_executions.return_value = []

    called: list[str] = []

    async def fake_pending(_s, mkt):
        called.append(mkt)
        return
        yield  # pragma: no cover —— 使其成为 async generator

    monkeypatch.setattr(sch, "_iter_users", lambda *a, **k: iter([("u1", store, None)]))
    monkeypatch.setattr("bottleneck_hunter.watchlist.market_hours.is_market_open",
                        lambda m: m == "a_stock")
    monkeypatch.setattr(ae, "auto_execute_pending", fake_pending)
    monkeypatch.setattr(ae, "is_auto_execute_enabled", lambda s: True)

    await sch.job_poll_resting_orders()
    assert called == ["a_stock"], f"开市市场应补执行 pending，实际 {called}"


@pytest.mark.asyncio
async def test_poll_job_skips_pending_when_market_closed(monkeypatch):
    from unittest.mock import MagicMock

    import bottleneck_hunter.watchlist.scheduler as sch
    from bottleneck_hunter.watchlist import auto_execute as ae

    store = MagicMock()
    store.get_resting_executions.return_value = []
    called: list[str] = []

    async def fake_pending(_s, mkt):
        called.append(mkt)
        return
        yield  # pragma: no cover

    monkeypatch.setattr(sch, "_iter_users", lambda *a, **k: iter([("u1", store, None)]))
    monkeypatch.setattr("bottleneck_hunter.watchlist.market_hours.is_market_open", lambda m: False)
    monkeypatch.setattr(ae, "auto_execute_pending", fake_pending)
    monkeypatch.setattr(ae, "is_auto_execute_enabled", lambda s: True)

    await sch.job_poll_resting_orders()
    assert called == [], "闭市不得补执行（那会用非可成交价成交）"
