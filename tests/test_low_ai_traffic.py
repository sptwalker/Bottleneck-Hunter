"""省流模式（low_ai_traffic）：只关低价值 AI 消耗，核心决策链不受影响。

病史（2026-11）：付费 token 中占比最大的是「决策链之外」的重复/辅助调用——
陈旧刷新每 6h 对每票跑一次情报+策略、论坛 AI 每 3h 发帖、催化剂判定、卖出复盘、论点检查。
这些不产生交易价值，却持续烧钱。省流模式把它们整体挂起到用户关闭为止。
"""
from unittest.mock import MagicMock

import pytest

from bottleneck_hunter.watchlist.store import WatchlistStore


@pytest.fixture
def store(tmp_path):
    return WatchlistStore(tmp_path / "s.db").for_user("u1")


def test_default_off(store):
    assert store.is_low_ai_traffic() is False


def test_toggle_roundtrip(store):
    store.set_auto_update_config("low_ai_traffic", "1")
    assert store.is_low_ai_traffic() is True
    store.set_auto_update_config("low_ai_traffic", "0")
    assert store.is_low_ai_traffic() is False


def test_low_mode_does_not_disable_core_decision(store):
    """省流模式不得连带关掉核心决策分类——那是产品价值本身。"""
    store.set_auto_update_config("low_ai_traffic", "1")
    assert store.is_auto_update_enabled("daily_decision") is True
    assert store.is_auto_update_enabled("weekly_strategy") is True


# ── job 层：省流时跳过 LLM，但保留无 LLM 的数据动作 ──────────────

@pytest.mark.asyncio
async def test_forum_ai_round_skipped(monkeypatch):
    from bottleneck_hunter.watchlist import scheduler as sch

    store = MagicMock()
    store.for_user.return_value.is_low_ai_traffic.return_value = True
    called = []
    monkeypatch.setattr(sch, "_auth_store", object())
    monkeypatch.setattr("bottleneck_hunter.watchlist.schedule_config.is_global_enabled", lambda s: True)
    monkeypatch.setattr(sch, "_iter_users", lambda *a, **k: iter([("u1", store, None)]))
    monkeypatch.setattr("bottleneck_hunter.watchlist.forum_ai.run_forum_ai_round",
                        lambda *a, **k: called.append(1))

    await sch.job_forum_ai_round()
    assert called == [], "省流模式下论坛 AI 不得调用 LLM"


@pytest.mark.asyncio
async def test_stale_refresh_skips_llm_but_still_fetches_price(monkeypatch):
    """省流时刷价照常（数据不省），只跳过情报/策略两次 LLM 调用。"""
    from bottleneck_hunter.watchlist import scheduler as sch

    store = MagicMock()
    store.is_low_ai_traffic.return_value = True
    store.get_auto_update_config.return_value = {"stale_threshold_hours": "24"}
    store.get_stale_tickers.return_value = [{"ticker": "AAA", "market": "a_stock"}]

    fetched, llm_calls = [], []
    monkeypatch.setattr("bottleneck_hunter.watchlist.price_pipeline.fetch_price_batch",
                        lambda *a, **k: fetched.append(1) or _noop_async())
    monkeypatch.setattr("bottleneck_hunter.watchlist.strategy_engine.refresh_intelligence_one",
                        lambda *a, **k: llm_calls.append("intel"))
    monkeypatch.setattr("bottleneck_hunter.watchlist.strategy_engine.refresh_strategy_one",
                        lambda *a, **k: llm_calls.append("strategy"))
    monkeypatch.setattr(sch, "_iter_users", lambda *a, **k: iter([("u1", store, None)]))

    await sch.job_stale_refresh()
    assert fetched, "省流模式不应跳过刷价"
    assert llm_calls == [], "省流模式必须跳过情报/策略 LLM"


@pytest.mark.asyncio
async def test_auto_review_skipped(monkeypatch):
    from bottleneck_hunter.watchlist import scheduler as sch

    store = MagicMock()
    store.is_low_ai_traffic.return_value = True
    ms = MagicMock()
    ms.get_trades_without_review.return_value = [{"id": "t1"}]
    store.for_market.return_value = ms
    called = []
    monkeypatch.setattr(sch, "_iter_users", lambda *a, **k: iter([("u1", store, None)]))
    monkeypatch.setattr("bottleneck_hunter.watchlist.trade_reviewer.run_batch_review",
                        lambda *a, **k: called.append(1))

    await sch.job_auto_review("a_stock")
    assert called == []


async def _noop_async():
    return None
