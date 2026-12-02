"""baostock 数据源包装 — A股日K线（前复权）。

baostock 免费、免 token，走自己的服务器（不依赖东方财富接口），作为 A股 K线的
高可靠兜底源：当 efinance/akshare（东方财富系）连不上时仍能取到历史行情。

注意：
- baostock 使用**全局会话**（login/logout），非线程安全 → 用模块级锁串行化。
- 只提供历史日频，无实时报价 → fetch_realtime 返回 None（实时交给 akshare/efinance/pytdx）。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timedelta

import pandas as pd

from bottleneck_hunter.data_provider.base import BaseFetcher, StandardQuote

logger = logging.getLogger(__name__)

# baostock 全局会话非线程安全：全进程串行化 query。
#
# 2026-12 修复（病史）：原实现**每票** login→query→logout，且串行在全局锁上。
# 实测 28 只 A股：28 次登录约 34 秒，加上查询总耗时 80 秒以上，而 `_fetch_one` 的
# 超时是 25 秒——排在后面的票必然被丢弃。东财限流的那些天，兜底源形同虚设，
# 当日 bar 只落 4/28，次日决策按旧价算仓位、缺口驱动又被「行情陈旧」拦掉。
# 两处改动：
#   ① 登录缓存：进程内只 login 一次，失败才重登（每次省 ~1.2s）；
#   ② 批量接口 `fetch_daily_many`：一次持锁、一次登录、连续查多票，
#      给价格管线做「补齐缺失票」用（见 price_pipeline._baostock_batch_fill）。
# 另加锁超时：baostock 的查询没有超时参数，可能永久挂起；若一直等锁，
# 一条挂死的查询会拖垮后续所有票。拿不到锁就立即放弃（交给其他源/下一轮）。
_bs_lock = threading.Lock()
_bs_logged_in = False
_LOCK_TIMEOUT_S = 8.0


def _ensure_login(bs) -> bool:
    """确保进程内已登录（缓存）。失败返回 False。"""
    global _bs_logged_in
    if _bs_logged_in:
        return True
    lg = bs.login()
    if lg.error_code != "0":
        logger.debug("baostock 登录失败: %s", lg.error_msg)
        return False
    _bs_logged_in = True
    return True


def _reset_session() -> None:
    """查询异常后置为未登录，下次调用会重登（会话可能已失效）。"""
    global _bs_logged_in
    _bs_logged_in = False


def _bs_code(ticker: str) -> str | None:
    """6位代码 → baostock 格式 sh.600xxx / sz.000xxx / sz.30xxxx。"""
    from bottleneck_hunter.watchlist.store_base import astock_exchange, extract_astock_code
    code = extract_astock_code(ticker)  # 全系统唯一 A股代码提取器（见 store_base）
    if not code:
        return None
    return f"{astock_exchange(code)}.{code}"  # 5/6=沪(含沪市ETF), 0/1/3=深


class BaostockFetcher(BaseFetcher):
    name = "baostock"
    priority = 3  # 排在 efinance(0)/akshare(1)/pytdx(2) 之后，作可靠兜底
    supported_markets = {"a_stock"}

    async def fetch_daily(self, ticker: str, days: int = 180) -> pd.DataFrame | None:
        code = _bs_code(ticker)
        if not code:
            return None
        out = await self.fetch_daily_many([ticker], days)
        return out.get(ticker)

    async def fetch_daily_many(self, tickers: list[str], days: int = 180) -> dict[str, pd.DataFrame]:
        """批量拉多只 A股日K：一次持锁、一次登录、连续查询。

        返回 {ticker: DataFrame}，查不到的票不出现在结果里（而非抛错）。
        锁拿不到（另一条查询挂死中）时立即返回空 dict——fail-open，交给其他源/下一轮。
        """
        codes = {t: _bs_code(t) for t in tickers}
        codes = {t: c for t, c in codes.items() if c}
        if not codes:
            return {}

        def _fetch() -> dict[str, pd.DataFrame]:
            try:
                import baostock as bs
            except ImportError:
                logger.warning("baostock 未安装")
                return {}

            if not _bs_lock.acquire(timeout=_LOCK_TIMEOUT_S):
                logger.warning("baostock 会话被占用超过 %.0fs，本批放弃（不拖累其他数据源）", _LOCK_TIMEOUT_S)
                return {}
            try:
                if not _ensure_login(bs):
                    return {}
                start_date = (datetime.now() - timedelta(days=max(days, 365))).strftime("%Y-%m-%d")
                end_date = datetime.now().strftime("%Y-%m-%d")
                out: dict[str, pd.DataFrame] = {}
                for tk, code in codes.items():
                    try:
                        rs = bs.query_history_k_data_plus(
                            code,
                            "date,open,high,low,close,volume,amount",
                            start_date=start_date, end_date=end_date,
                            frequency="d", adjustflag="2",  # 2=前复权(qfq)，与 akshare 一致
                        )
                        if rs.error_code != "0":
                            logger.debug("baostock 查询失败 %s: %s", code, rs.error_msg)
                            continue
                        rows = []
                        while rs.next():
                            d, o, h, low, c, vol, amt = rs.get_row_data()
                            if not c:  # 停牌日 close 为空 → 跳过
                                continue
                            rows.append({
                                "date": d,
                                "open": float(o or 0),
                                "high": float(h or 0),
                                "low": float(low or 0),
                                "close": float(c),
                                "volume": int(float(vol or 0)),
                                "amount": float(amt or 0),
                            })
                        if not rows:
                            continue
                        df = pd.DataFrame(rows)
                        if days < len(df):
                            df = df.tail(days).reset_index(drop=True)
                        out[tk] = df
                    except Exception as e:  # noqa: BLE001 —— 单票失败不影响其余
                        logger.warning("baostock 查询异常 %s: %s", code, e)
                        _reset_session()  # 会话可能已失效，下一批重登
                        break
                return out
            finally:
                _bs_lock.release()

        return await asyncio.to_thread(_fetch)

        return await asyncio.to_thread(_fetch)

    async def fetch_realtime(self, ticker: str) -> StandardQuote | None:
        # baostock 仅历史数据，无实时报价
        return None
