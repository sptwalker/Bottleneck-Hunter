"""行情新鲜度判定 — 按「交易日」而非「抓取时刻」判断一根 bar 是否还能用于撮合。

病史（2026-11）：挂单撮合的过期判据原本是 `fetched_at` 距今 36 小时。缺陷在于
`fetched_at` 是**抓取时刻**：周末两天不跑价，周一开盘时它必然已超 36 小时，于是
挂单永远被判"过旧"、永不撮合，直到 14 天到期（实测 688376/002025 两笔就是这么卡死的）。

正确的判据是 bar 的**交易日**：周末/节假日不产生新 bar，"最新 bar 是上周五收盘价"
完全正常；只有在正常交易日结束后仍未拿到该日 bar，才说明数据真的缺了。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

_BJ = ZoneInfo("Asia/Shanghai")

#: 这些市场按 A 股交易日历近似（中国节假日对港/美股同样不交易的可能性低，故只用于 A 股）。
_A_SHARE_MARKET = "a_stock"


def _parse_date(raw: str) -> date | None:
    """从 'YYYY-MM-DD' 或带时间的 ISO 串里取日期。"""
    text = (raw or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _last_trading_day(now_bj: datetime, market: str) -> date:
    """最近一个「已收盘」的交易日（近似：跳过周末；不处理法定节假日）。

    当日若尚未收盘，交易日的"有效最近收盘"仍是上一个交易日。
    """
    if (market or "").lower() == _A_SHARE_MARKET:
        close_hour, close_min = 15, 0
    else:
        # 美股在北京时间凌晨收盘：05:30 之前算"昨晚那个交易日尚未落定"，
        # 这里统一按保守口径取「北京时间今天」作为候选交易日，由调用方的容差吸收。
        close_hour, close_min = 5, 30

    d = now_bj.date()
    if (now_bj.hour, now_bj.minute) < (close_hour, close_min):
        d -= timedelta(days=1)
    while d.weekday() >= 5:  # 5=周六 6=周日
        d -= timedelta(days=1)
    return d


def bar_age_trading_days(bar_date: str, market: str = "a_stock",
                         fetched_at: str = "", now_bj: datetime | None = None) -> int:
    """bar 的交易日距最近收盘交易日有几个交易日。0 = 最新，1 = 上一个交易日。

    bar_date 缺失或无法解析时返回 0（不拦）——没有日期信息时不该凭空判定为陈旧；
    真正的"无数据"由调用方的 `if not real_px` 分支处理。

    fetched_at 仅在 bar_date 缺失时作为兜底参考。
    """
    d = _parse_date(bar_date) or _parse_date(fetched_at)
    if d is None:
        return 0
    now = now_bj or datetime.now(_BJ)
    last = _last_trading_day(now, market)
    if d >= last:
        return 0
    # 数中间的交易日数（不含周末，不含节假日近似）
    days = 0
    cur = last
    while cur > d and days < 30:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:
            days += 1
    return days


if __name__ == "__main__":
    # 自检：周末不产生新 bar，"最新 bar 是上周五"必须判为新鲜
    def bj(y, m, d, h, mi):
        return datetime(y, m, d, h, mi, tzinfo=_BJ)

    # 2026-11-14 是周六，最近收盘交易日是周五 11-13
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=bj(2026, 11, 14, 10, 0)) == 0
    # 周一早盘：最新 bar 仍是上周五 → 新鲜
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=bj(2026, 11, 16, 9, 40)) == 0
    # 周二：上周五的 bar 已过 1 个交易日
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=bj(2026, 11, 17, 10, 0)) == 1
    # 当日盘中（未收盘）：今天不产生有效收盘 bar，昨天的是最新
    assert bar_age_trading_days("2026-11-13", "a_stock", now_bj=bj(2026, 11, 16, 10, 0)) == 0
    # 无日期不拦
    assert bar_age_trading_days("", "a_stock") == 0
    print("data_freshness self-check OK")
