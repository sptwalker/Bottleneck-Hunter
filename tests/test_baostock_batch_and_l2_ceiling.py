"""2026-12 修复：baostock 兜底批量补齐 + L2 逃逸不得抬目标。

病史一（baostock）：每票一次 login/logout + 全局串行，28 只约 80 秒 ≫ `_fetch_one` 的 25 秒超时，
东财限流时当日 bar 只落 4/28，次日决策按旧价算、缺口驱动又被「行情陈旧」拦掉。
修法：进程内登录缓存 + `fetch_daily_many` 一次持锁连续查询 + 价格管线对缺失票批量补齐。

病史二（L2）：漂移逃逸每天触发一次重生成，LLM 每次都给同一个高目标（52%），
单轮步长上限 10pct 于是变成每日 +10pct 棘轮：21→31→41→51→52，而账户停在 5%。
修法：欠配时以逃逸前目标为上限（可下调，不可上调）。
"""
import sys
import types

import pandas as pd
import pytest

from bottleneck_hunter.data_provider.fetchers import baostock_fetcher as bf
from bottleneck_hunter.watchlist.store import WatchlistStore


# ── baostock：登录缓存 + 批量 ─────────────────────────────

class _RS:
    def __init__(self, rows):
        self.error_code = "0"
        self._rows = rows
        self._i = -1

    def next(self):
        self._i += 1
        return self._i < len(self._rows)

    def get_row_data(self):
        return self._rows[self._i]


def _fake_bs(calls: dict, rows_by_code: dict):
    def login():
        calls["login"] = calls.get("login", 0) + 1
        return types.SimpleNamespace(error_code="0", error_msg="")

    def query(code, fields, **kw):
        calls["query"] = calls.get("query", 0) + 1
        return _RS(rows_by_code.get(code, []))

    return types.SimpleNamespace(login=login, logout=lambda: None,
                                 query_history_k_data_plus=query)


@pytest.fixture(autouse=True)
def _reset_bs():
    bf._reset_session()
    yield
    bf._reset_session()


async def test_login_cached_across_calls(monkeypatch):
    calls: dict = {}
    rows = {"sh.600519": [("2026-12-01", "1", "2", "0.5", "1.5", "100", "1000")]}
    monkeypatch.setitem(sys.modules, "baostock", _fake_bs(calls, rows))

    f = bf.BaostockFetcher()
    assert await f.fetch_daily("600519.SS", 30) is not None
    assert await f.fetch_daily("600519.SS", 30) is not None
    assert calls["login"] == 1, "登录必须复用，不能每票重登"
    assert calls["query"] == 2


async def test_fetch_daily_many_one_login(monkeypatch):
    calls: dict = {}
    row = [("2026-12-01", "1", "2", "0.5", "1.5", "100", "1000")]
    rows = {"sh.600519": row, "sz.000001": row, "sz.300750": row}
    monkeypatch.setitem(sys.modules, "baostock", _fake_bs(calls, rows))

    out = await bf.BaostockFetcher().fetch_daily_many(["600519.SS", "000001.SZ", "300750.SZ"], 30)
    assert set(out) == {"600519.SS", "000001.SZ", "300750.SZ"}
    assert calls["login"] == 1
    assert all(isinstance(df, pd.DataFrame) and len(df) == 1 for df in out.values())


async def test_fetch_daily_many_skips_unknown_code(monkeypatch):
    calls: dict = {}
    monkeypatch.setitem(sys.modules, "baostock", _fake_bs(calls, {}))
    out = await bf.BaostockFetcher().fetch_daily_many(["NOTACODE"], 30)
    assert out == {} and calls.get("query", 0) == 0


# ── 价格管线：缺失票批量补齐 ─────────────────────────────

async def test_batch_fill_updates_missing_ticker(tmp_path, monkeypatch):
    from bottleneck_hunter.watchlist import price_pipeline as pp

    store = WatchlistStore(tmp_path / "p.db").for_market("a_stock")
    store.add({"ticker": "600519.SS", "company_name": "贵州茅台", "market": "a_stock", "tier": "focus"})

    from datetime import datetime
    from zoneinfo import ZoneInfo

    from bottleneck_hunter.watchlist.data_freshness import _last_trading_day

    # 用「最近一个已收盘交易日」：盘中落盘的当日 bar 会被标 provisional，默认查询看不到
    today = _last_trading_day(datetime.now(ZoneInfo("Asia/Shanghai")), "a_stock").isoformat()

    async def fake_many(tickers, days=180):
        return {"600519.SS": pd.DataFrame([{
            "date": today, "open": 1.0, "high": 1.0, "low": 1.0,
            "close": 1.0, "volume": 100, "amount": 100.0}])}

    monkeypatch.setattr(bf.BaostockFetcher, "fetch_daily_many", lambda self, tk, d=180: fake_many(tk, d))
    out = await pp._baostock_batch_fill(["600519.SS"], store, "a_stock", 30)
    assert out == {"600519.SS": "ok"}
    assert store.get_latest_snapshot("600519.SS"), "补齐后必须落库"


# ── L2：逃逸重生成不得抬目标 ─────────────────────────────

def test_equity_ceiling_clamps_and_adjusts_cash():
    from bottleneck_hunter.watchlist.decision_engine import _apply_equity_ceiling

    result = {"target_allocation": {"equity_pct": 52.0, "cash_pct": 48.0}}
    warn = _apply_equity_ceiling(result, 21.0)
    ta = result["target_allocation"]
    assert ta["equity_pct"] == 21.0
    assert ta["cash_pct"] == 79.0, "现金必须同幅上调，两项之和仍为 100"
    assert ta["_equity_ceiling_from"] == 52.0
    assert warn and "回钳" in warn


def test_equity_ceiling_allows_lowering():
    from bottleneck_hunter.watchlist.decision_engine import _apply_equity_ceiling

    result = {"target_allocation": {"equity_pct": 15.0, "cash_pct": 85.0}}
    assert _apply_equity_ceiling(result, 21.0) is None
    assert result["target_allocation"]["equity_pct"] == 15.0


def test_equity_ceiling_none_is_noop():
    from bottleneck_hunter.watchlist.decision_engine import _apply_equity_ceiling

    result = {"target_allocation": {"equity_pct": 52.0, "cash_pct": 48.0}}
    assert _apply_equity_ceiling(result, None) is None
    assert result["target_allocation"]["equity_pct"] == 52.0


def test_equity_ceiling_tolerates_missing_fields():
    from bottleneck_hunter.watchlist.decision_engine import _apply_equity_ceiling

    assert _apply_equity_ceiling({}, 21.0) is None
    assert _apply_equity_ceiling({"target_allocation": {}}, 21.0) is None
