"""2026-11 复核修复：挂单新鲜度判据、台账投委会统计、L2 目标跳变限制、成本表补齐。"""
from datetime import datetime
from zoneinfo import ZoneInfo

from bottleneck_hunter.watchlist.data_freshness import bar_age_trading_days

BJ = ZoneInfo("Asia/Shanghai")


def _bj(y, m, d, h, mi):
    return datetime(y, m, d, h, mi, tzinfo=BJ)


# ── 挂单新鲜度：按交易日而不是抓取时刻 ──

def test_weekend_does_not_age_bar():
    """周六看周五的 bar 必须判新鲜——旧判据按 fetched_at 36h 会把整周末的挂单全判过期。"""
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=_bj(2026, 11, 14, 10, 0)) == 0
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=_bj(2026, 11, 15, 10, 0)) == 0


def test_monday_premarket_still_fresh():
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=_bj(2026, 11, 16, 9, 40)) == 0


def test_bar_ages_one_trading_day_at_a_time():
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=_bj(2026, 11, 17, 10, 0)) == 1
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=_bj(2026, 11, 18, 10, 0)) == 2


def test_missing_date_does_not_block():
    """没有日期信息时不该凭空判陈旧——真正的无数据由调用方另判。"""
    assert bar_age_trading_days("", "a_stock") == 0


# ── 成本表：minimax 不得落到 openai 兜底 ──

def test_minimax_cost_not_falling_back_to_openai():
    from bottleneck_hunter.watchlist.budget import estimate_cost

    mini = estimate_cost("minimax", 1_000_000, 0)
    openai = estimate_cost("openai", 1_000_000, 0)
    assert mini < openai / 5          # 此前缺省落到 openai → 成本被放大 10 倍以上


def test_unknown_provider_still_conservative():
    from bottleneck_hunter.watchlist.budget import estimate_cost

    assert estimate_cost("nope-not-a-provider", 1_000_000, 0) > 0


# ── L2 目标权益单轮跳变限制 ──

def test_equity_step_is_capped_upward():
    from bottleneck_hunter.watchlist.decision_engine import _limit_target_equity_step

    prev = {"result_json": {"target_allocation": {"equity_pct": 20, "cash_pct": 57}}}
    cur = {"target_allocation": {"equity_pct": 36, "cash_pct": 44}}
    warn = _limit_target_equity_step(cur, prev, max_step=10)
    assert warn and "已收敛至 30" in warn
    assert cur["target_allocation"]["equity_pct"] == 30.0


def test_equity_step_allows_small_change():
    from bottleneck_hunter.watchlist.decision_engine import _limit_target_equity_step

    prev = {"result_json": {"target_allocation": {"equity_pct": 30}}}
    cur = {"target_allocation": {"equity_pct": 36}}
    assert _limit_target_equity_step(cur, prev) is None
    assert cur["target_allocation"]["equity_pct"] == 36


def test_equity_step_no_previous_plan_is_unlimited():
    from bottleneck_hunter.watchlist.decision_engine import _limit_target_equity_step

    cur = {"target_allocation": {"equity_pct": 60}}
    assert _limit_target_equity_step(cur, None) is None
    assert cur["target_allocation"]["equity_pct"] == 60


# ── 情报省流：聚合指纹一致即跳过 LLM ──

def test_aggregate_fingerprint_detects_change():
    from bottleneck_hunter.watchlist.strategy_engine import _aggregate_fingerprint, _same_aggregate

    agg = {"price": {"close": 10}, "news": {}, "sec": {}, "options": {}, "earnings": {}, "scorecard": {}}
    fp = _aggregate_fingerprint(agg)
    assert _same_aggregate({"aggregate_fingerprint": fp}, agg)
    agg2 = {**agg, "price": {"close": 11}}
    assert not _same_aggregate({"aggregate_fingerprint": fp}, agg2)


def test_same_aggregate_without_fingerprint_falls_back_to_text():
    """历史行没有指纹字段 → 按各 summary 文本比对；都不一致时保守走 LLM。"""
    from bottleneck_hunter.watchlist.strategy_engine import _same_aggregate

    agg = {"price": {"close": 10}, "news": {}, "sec": {}, "options": {}, "earnings": {}, "scorecard": {}}
    prev = {"price_summary": '{"close": 10}', "news_summary": "{}", "sec_summary": "{}",
            "options_summary": "{}", "earnings_summary": "{}", "source_scorecard_summary": "{}"}
    assert _same_aggregate(prev, agg)
    assert not _same_aggregate({**prev, "price_summary": '{"close": 9}'}, agg)
    assert not _same_aggregate({}, agg)


# ── 闭市不自动成交（2026-11-15 复核实测：周日晚 A 股成交） ──

def test_auto_execute_skips_when_market_closed(tmp_path):
    import asyncio
    from unittest.mock import patch

    from bottleneck_hunter.watchlist.auto_execute import auto_execute_pending
    from bottleneck_hunter.watchlist.store import WatchlistStore

    store = WatchlistStore(str(tmp_path / "ae.db")).for_user("u1").for_market("a_stock")

    async def _run():
        return [e async for e in auto_execute_pending(store, "a_stock")]

    with patch("bottleneck_hunter.watchlist.market_hours.is_market_open", return_value=False):
        events = asyncio.run(_run())
    assert events and events[0]["data"]["reason"] == "market_closed"


# ── 策略指纹：输入未变必须真的跳过（2026-11-25）──

async def test_strategy_skipped_when_inputs_unchanged(tmp_path, monkeypatch):
    """原指纹含 `intel.id` / `prev.version`，两者每次都自增 → 永远不相等，这道闸从未命中。

    实测周六单日仍跑 46 次 strategy_generation。改为按「情报内容哈希 + UZI 历史哈希」后，
    输入不变时必须直接沿用上一版。
    """
    import hashlib
    import json

    from bottleneck_hunter.watchlist import strategy_engine as se
    from bottleneck_hunter.watchlist.store import WatchlistStore

    store = WatchlistStore(tmp_path / "s.db").for_user("u1").for_market("us_stock")
    eid = store.add({"ticker": "AAA", "company_name": "AAA", "tier": "focus", "market": "us_stock"})
    intel_id, _ = store.create_intelligence(eid, "AAA")
    store.complete_intelligence(intel_id, aggregate_fingerprint="FP-CONTENT", brief_text="旧简报")
    uzi = store.get_uzi_history(eid, limit=3)
    uzi_sig = hashlib.sha256(
        json.dumps(uzi, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    sid, _ver = store.create_strategy(eid, "AAA", intel_id)
    store.complete_strategy(sid, input_fingerprint=f"FP-CONTENT|{uzi_sig}")

    def _boom(*a, **k):
        raise AssertionError("输入未变却调用了 LLM")

    monkeypatch.setattr(se, "get_llm_for_position", _boom)

    events = [e async for e in se.refresh_strategy_one("AAA", eid, store, budget=None)]
    assert any(e.get("event") == "stock_strategy_skip" for e in events), events
