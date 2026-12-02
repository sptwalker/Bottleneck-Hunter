"""APScheduler integration for watchlist data pipelines.

Provides scheduled jobs for dual-market support (US stocks + A-stocks).
Uses AsyncIOScheduler to run inside FastAPI's event loop.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from bottleneck_hunter.watchlist.budget import BudgetTracker
from bottleneck_hunter.watchlist.store import WatchlistStore

# 时区常量：全系统统一北京时间。APScheduler CronTrigger 使用本地时间 + timezone 参数。
# 中国无夏令时（Asia/Shanghai 恒为 UTC+8），美股任务已在 schedule_config 里换算为对应北京时刻。
_TZ_CN = ZoneInfo("Asia/Shanghai")              # CST (UTC+8)，无夏令时

logger = logging.getLogger(__name__)

_scheduler = None
_wl_store: WatchlistStore | None = None
_budget: BudgetTracker | None = None
_auth_store = None  # AuthStore 实例，用于获取活跃用户列表

# 长期未登录阈值（天）：超过即视为休眠，冻结其全部定时自动化直到重新登录（update_last_login 刷新）。
# ponytail: 30 天硬编码；需按套餐/角色差异化再抽成配置，YAGNI 暂不做。
_DORMANT_DAYS = 30


def _get_active_user_stores(category: str | None = None) -> list[tuple[str, WatchlistStore, BudgetTracker]]:
    """返回活跃用户的 (user_id, store, budget) 三元组，供定时任务遍历。

    category 非空时按自动更新配置门控：
    - 全局总开关 auto_update_global_enabled='0' → 系统级停用，返回 []。
    - 逐用户读 auto_update_config，master 或该 category 开关为 '0' 的用户被跳过。
    category 为空时保持旧行为（不门控，兼容非分类调用）。
    """
    if not _wl_store:
        return []
    # 全局 kill-switch（管理员级）
    if category is not None:
        try:
            from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
            if not is_global_enabled(_auth_store):
                logger.info("自动更新全局总开关关闭，跳过 category=%s", category)
                return []
        except Exception:
            pass
    if not _auth_store:
        # 未配置认证时，用全局 store（兼容单用户模式）
        store = _wl_store
        if category is not None and not store.is_auto_update_enabled(category):
            return []
        return [("", store, _budget or BudgetTracker(store))]
    user_ids = _auth_store.list_active_user_ids()
    if not user_ids:
        return []
    result = []
    for uid in user_ids:
        # 最低运行需求门控：没配/无有效 LLM 或长期未登录的用户，冻结其全部定时自动化。
        # 单点拦截——所有定时任务都经此门，故一处过滤即全线冻结；被冻用户不会进决策链，
        # 因此也不再撞「无可用 LLM」污染守卫超期报警（用户诉求 3 的降噪由此自然达成）。
        if category is not None and not _user_eligible_for_automation(uid):
            continue
        user_store = _wl_store.for_user(uid)
        if category is not None and not user_store.is_auto_update_enabled(category):
            logger.debug("用户 %s 关闭了 %s 自动更新，跳过", uid[:8], category)
            continue
        user_budget = BudgetTracker(user_store)
        result.append((uid, user_store, user_budget))
    return result


def _user_eligible_for_automation(uid: str) -> bool:
    """用户是否满足定时自动化的最低运行需求：① 至少一个可用 LLM；② 非长期未登录（休眠）。

    ① 无有效 LLM（没配 Key / Key 全认证失效·欠费硬死）→ 决策链每轮必撞「无可用 LLM」，跑也白跑，
       且会把「用户没配 Key」误报成系统超期异常（生产守卫噪音根因）。冻结直到其配置达标。
    ② last_login_at 超 _DORMANT_DAYS 天 → 休眠用户，冻结直到重新登录刷新 last_login_at。
       从未登录(last_login_at 空)不据此冻结——新注册用户可能正在配置中，且未配 Key 已由 ① 拦下。
    数据源不设门：免费源(yfinance/akshare)经 _global_store 系统级统一拉取、与用户配置无关，
    「没配付费数据 Key」不算低于最低需求（否则会误冻绝大多数免费档用户）。
    fail-open：判定所需信息取不到时放行（宁可多跑一轮，不误冻真实用户）。"""
    if not uid:
        return True
    try:
        from bottleneck_hunter.llm_clients.factory import has_usable_llm
        if not has_usable_llm(uid):
            logger.info("用户 %s 无可用 LLM，冻结其定时自动化（待配置有效 Key 后恢复）", uid[:8])
            return False
    except Exception:  # noqa: BLE001  判定失败＝信息不足→放行，不因熔断表/工厂故障误冻
        pass
    try:
        if _auth_store is None:
            return True
        user = _auth_store.get_user_by_id(uid)
        last = user.last_login_at if user else None
        if last:
            from datetime import timedelta
            dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - dt > timedelta(days=_DORMANT_DAYS):
                logger.info("用户 %s 已 %d+ 天未登录，冻结其定时自动化（重新登录后恢复）", uid[:8], _DORMANT_DAYS)
                return False
    except Exception:  # noqa: BLE001  时间解析/读库失败→放行
        pass
    return True


def _iter_users(category: str | None = None):
    """遍历活跃用户，并在每个用户的处理期间设置请求级「当前用户」上下文。

    供后台任务使用：确保下游 LLM/数据源 KEY 严格按该用户解析（不会误用他人 KEY）。
    """
    from bottleneck_hunter.auth.current_user import reset_current_user, set_current_user
    for uid, store, budget in _get_active_user_stores(category):
        tok = set_current_user(uid)
        try:
            yield uid, store, budget
        finally:
            reset_current_user(tok)


def _global_store() -> WatchlistStore | None:
    """客观数据全局拉取用的 unbound store（_user_id=''）：其读写走共享桶、观察池票取全体并集。

    只受管理员全局总开关(kill-switch)控制，不看任何用户的 category 开关——客观免费数据对所有人相同、
    无 Key 归属，由系统统一保障。总开关关闭或未初始化 → 返回 None(不跑)。
    """
    if not _wl_store:
        return None
    try:
        from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
        if not is_global_enabled(_auth_store):
            logger.info("自动更新全局总开关关闭，跳过客观数据全局拉取")
            return None
    except Exception:  # noqa: BLE001
        pass
    return _wl_store  # unbound：get_tickers_by_market 返回全体并集；save/read 走共享桶


def _stamp_heartbeat(job_id: str, *, status: str, note: str = "") -> None:
    """给一次 job 触发盖心跳章到 pipeline_status['job:<id>']（全局单例表）。失败不影响 job。

    last_run_at 只在 success/error（job 确已执行完）时更新——running 中途不刷，
    避免长任务/崩溃把「最近成功时刻」污染成「最近启动时刻」。守卫据此判超期/失败。
    """
    if not _wl_store:
        return
    try:
        fields: dict = {"last_status": status}
        if status != "running":
            fields["last_run_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        fields["last_error"] = note[:200] if note else ""
        _wl_store.update_pipeline_status(f"job:{job_id}", **fields)
    except Exception:  # noqa: BLE001
        pass


def _wrap_job_heartbeat(job_id: str, func):
    """把 job 包一层心跳盖章（单点覆盖所有已注册 job）：跑前 running、成功 success、异常 error 后重抛。

    这是守卫据以发现「调度器漏跑」的唯一数据源——无需逐 job 改。
    """
    async def _hb_wrapped(**kw):
        _stamp_heartbeat(job_id, status="running")
        try:
            result = await func(**kw)
        except Exception as e:  # noqa: BLE001
            _stamp_heartbeat(job_id, status="error", note=str(e))
            raise
        _stamp_heartbeat(job_id, status="success")
        return result
    _hb_wrapped.__name__ = getattr(func, "__name__", "job")
    return _hb_wrapped


def init_scheduler(store: WatchlistStore, auth_store=None) -> object | None:
    """Create and configure scheduler. Returns the scheduler or None if APScheduler not installed."""
    global _scheduler, _wl_store, _budget, _auth_store
    _wl_store = store
    _budget = BudgetTracker(store)
    _auth_store = auth_store

    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
    except ImportError:
        logger.warning("APScheduler not installed, scheduler disabled. pip install apscheduler")
        return None

    # 调度器统一北京时区；misfire_grace_time=3600 覆盖事件循环晚点/短暂重启（默认仅 1 秒会漏跑），
    # coalesce 防重启后堆积重复跑。
    _scheduler = AsyncIOScheduler(
        timezone="Asia/Shanghai",
        job_defaults={"misfire_grace_time": 3600, "coalesce": True, "max_instances": 1},
    )

    # 从全局时间表配置注册所有任务（无配置时回退默认时间）。触发时间可由管理员改后 reschedule。
    from bottleneck_hunter.watchlist.schedule_config import get_global_schedule
    schedule = get_global_schedule(auth_store)
    for spec in _JOB_SPECS:
        job_id, func, kw, _tz, _kind, name = spec
        _scheduler.add_job(
            _wrap_job_heartbeat(job_id, func), _make_trigger(spec, schedule),
            id=job_id, name=name, kwargs=(kw or None),
            replace_existing=True, max_instances=1, coalesce=True,
        )

    logger.info("Watchlist scheduler configured with %d jobs (含陈旧兜底刷新 + 全量刷新，可配可开关)",
                len(_JOB_SPECS))
    # 操作日志保留清理：每天 03:30 删 >30 天（不入可配时间表，固定后台维护）
    try:
        from apscheduler.triggers.cron import CronTrigger
        _scheduler.add_job(job_oplog_prune, CronTrigger(hour=3, minute=30, timezone=_TZ_CN),
                           id="oplog_prune", name="Operation log retention (30d)",
                           replace_existing=True, max_instances=1, coalesce=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("注册操作日志清理任务失败: %s", e)
    return _scheduler


def reschedule_all_from_config() -> None:
    """按最新全局时间表重排所有任务（管理员改时间后免重启生效）。"""
    if not _scheduler:
        return
    from bottleneck_hunter.watchlist.schedule_config import get_global_schedule
    schedule = get_global_schedule(_auth_store)
    for spec in _JOB_SPECS:
        job_id = spec[0]
        try:
            _scheduler.reschedule_job(job_id, trigger=_make_trigger(spec, schedule))
        except Exception as e:
            logger.warning("reschedule %s 失败: %s", job_id, e)
    logger.info("已按最新配置重排 %d 个定时任务", len(_JOB_SPECS))


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            logger.warning("Scheduler shutdown error", exc_info=True)
        _scheduler = None


def is_scheduler_running() -> bool:
    """调度器是否存活——供 /healthz 就绪探针判断后台任务线程未死。"""
    return bool(_scheduler and getattr(_scheduler, "running", False))


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------

def _oplog(uid: str, title: str, *, market: str = "", detail: str = "已完成",
           result: str = "success", error: str = "") -> None:
    """记一条「系统自动更新」操作日志（供用户在实时操作日志里看到）。失败不影响 job。"""
    if not uid:
        return
    try:
        from bottleneck_hunter.web.oplog import record_operation
        if error:
            record_operation(uid, title, category="error", detail=error[:200], result="fail", market=market)
        else:
            record_operation(uid, title, category="auto_update", detail=detail, result=result, market=market)
    except Exception:  # noqa: BLE001
        pass


# 基准 yfinance 码 → Gangtise 指数 gtsCode。生产机房 yfinance/akshare 被墙时，靠此表走 Gangtise
# `index/kline/daily` 兜底基准历史，根治 US/HK portfolio_beta 恒 0。
# 全部 gtsCode 经 securities/search + index 端点**活体实测**取到真实收盘（2026-08）：
#   ^GSPC→SPX.SPI(标普500)、^IXIC→IXIC.O(纳指综合)、000300.SS→000300.SH(沪深300)、^HSI→HSI.HI(恒指)。
# 旧注释「US/HK 指数一律 400」为误判——根因是旧码只接统一 kline/daily 端点，非 Gangtise 无能力。
_GTS_BENCHMARK_CODE: dict[str, str] = {
    "^GSPC": "SPX.SPI",
    "^IXIC": "IXIC.O",
    "000300.SS": "000300.SH",
    "^HSI": "HSI.HI",
}


def _gangtise_benchmark_backfill(store: WatchlistStore, market: str, bench_code: str) -> int:
    """yfinance/akshare 取不到基准时的 Gangtise 兜底（同步，requests 阻塞 → 调用方 to_thread）。

    覆盖美/A/港三市场宽基基准：均走 `index/kline/daily`（指数专用端点，个股端点对指数返回 0 行）。
    取近 ~4y 日收盘，落 market_snapshots，ticker 用 yfinance 码(bench_code) 以对齐下游
    get_snapshots / _rebase_benchmark / _portfolio_risk_summary 的查询键。凭据走受控全局 key。
    """
    gts_code = _GTS_BENCHMARK_CODE.get(bench_code)
    if not gts_code:
        return 0  # 该市场基准无 Gangtise 指数码映射，诚实缺省（不臆造端点）
    from bottleneck_hunter.data_provider.data_source_catalog import resolve_gangtise_credentials
    creds = resolve_gangtise_credentials("")  # admin 双开关授权；缺则 None → 不兜底
    if not creds:
        return 0
    ak, sk = creds
    from bottleneck_hunter.data_provider.gangtise_client import GangtiseError, fetch_quote_history
    end = datetime.now(_TZ_CN).date()
    start = end.replace(year=end.year - 4)
    try:
        series = fetch_quote_history(
            ak, sk, [gts_code], start.isoformat(), end.isoformat(), is_index=True
        ).get(gts_code, [])
    except GangtiseError as e:
        logger.warning("Gangtise 基准兜底(%s) 失败: %s", gts_code, e)
        return 0
    if not series:
        return 0
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    prev = None
    snaps = []
    for d, close in series:  # fetch_quote_history 已按表内顺序（升序）返回
        change_pct = round((close - prev) / prev * 100, 2) if prev else 0.0
        snaps.append({"ticker": bench_code, "date": d, "close": close,
                      "change_pct": change_pct, "market": market, "fetched_at": now_iso})
        prev = close
    n = store.save_snapshots(snaps)
    logger.info("Gangtise 基准兜底 %s→%s 落库 %d 条", gts_code, bench_code, n)
    return n


# 指数码抓不到（生产 yfinance 限流+无 Gangtise 凭据时 ^GSPC 实测 0 行）→ 用跟踪 ETF 代理。
# ETF 与指数差一个费率+分红口径，对「区间收益/β」足够；落库仍用指数码以对齐下游查询键。
_BENCH_PROXY_ETF = {"^GSPC": "SPY", "^HSI": "2800.HK"}


async def _proxy_etf_benchmark_backfill(store: WatchlistStore, market: str, bench_code: str) -> int:
    from bottleneck_hunter.watchlist.price_pipeline import fetch_price_batch

    etf = _BENCH_PROXY_ETF[bench_code]
    await fetch_price_batch([etf], store, days=1000, market=market)
    rows = store.get_snapshots(etf, days=1000)
    n = store.save_snapshots([{**r, "ticker": bench_code} for r in rows]) if rows else 0
    logger.info("基准代理 %s→%s 落库 %d 条", etf, bench_code, n)
    return n


async def job_price_update(market: str = "us_stock") -> dict[str, str]:
    """全局拉取全体用户观察池并集的价格（客观免费数据，落共享层，只受全局总开关控制）。"""
    import asyncio

    from bottleneck_hunter.watchlist.price_pipeline import fetch_price_batch

    store = _global_store()
    if store is None:
        return {}
    tickers = store.get_tickers_by_market().get(market, [])  # unbound → 全体并集

    # A: 基准指数单独深抓 ~4y 历史并落库，供 VIP 净值对照/回测基准对齐早期结算日。
    #    与观察池票分开抓(days=1000)，避免整池深抓；best-effort，失败不影响主价格任务。
    #    ponytail: 每轮重抓一只指数(幂等 INSERT OR REPLACE)成本可忽略；A股/港股指数代码
    #    若某 fetcher 不认后缀则基准诚实缺省，主用例美股 ^GSPC 走 yfinance 稳。
    try:
        from bottleneck_hunter.watchlist.macro_data import default_benchmark_ticker
        bench_code, _bench_label = default_benchmark_ticker(market)
        if bench_code:
            await fetch_price_batch([bench_code], store, days=1000, market=market)
            # 生产机房 yfinance/akshare 被墙时基准桶为空 → VIP/L2 portfolio_beta 恒 0、净值无基准对照。
            # 实测：Gangtise `index/kline/daily` 供美/A/港三市场宽基指数真实收盘（SPX.SPI/IXIC.O/
            # 000300.SH/HSI.HI 均已活体验证）。故三市场基准均可走 Gangtise 兜底；落库仍用 yfinance
            # 码(bench_code)以对齐下游 get_snapshots。未映射的基准码诚实缺省（不臆造端点）。
            if not store.get_snapshots(bench_code, days=5):
                await asyncio.to_thread(_gangtise_benchmark_backfill, store, market, bench_code)
            if not store.get_snapshots(bench_code, days=5) and bench_code in _BENCH_PROXY_ETF:
                await _proxy_etf_benchmark_backfill(store, market, bench_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("基准指数抓取失败 (%s): %s", market, e)

    if not tickers:
        return {}

    logger.info("Price update (%s/global) starting for %d tickers(并集)", market, len(tickers))
    store.update_pipeline_status("price", last_status="running", stocks_total=len(tickers))
    try:
        results = await fetch_price_batch(tickers, store, market=market)
        ok_count = sum(1 for v in results.values() if v == "ok")
        fail_count = sum(1 for v in results.values() if isinstance(v, str) and v.startswith("error"))
        # stale = 有数据但停在上一交易日（兜底源当日 EOD 未出/限流）。它不是成功：
        # 记进 fail 维度，否则「27/27 success」会继续掩盖当日 bar 缺失（实测 16:00 只落 4/28）。
        stale_count = sum(1 for v in results.values() if v == "stale")
        fail_count += stale_count
        status = "success" if fail_count == 0 else ("partial" if ok_count > 0 else "error")
        error_msg = ""
        if fail_count:
            parts = []
            if stale_count:
                parts.append(f"{stale_count} 只行情停在上一交易日")
            if fail_count > stale_count:
                parts.append(f"{fail_count - stale_count} 只抓取失败")
            error_msg = f"{fail_count}/{len(results)} tickers failed（" + "，".join(parts) + "）"
        store.update_pipeline_status(
            "price",
            last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            last_status=status, last_error=error_msg,
            stocks_processed=ok_count, stocks_total=len(tickers),
        )
        logger.info("Price update (%s/global) done: %d/%d 并集票(全体共享一次)", market, ok_count, len(tickers))
        _oplog("", "行情自动更新(全局)", market=market, result=("fail" if status == "error" else status),
               detail=f"并集 {len(tickers)} 票，成功 {ok_count}" + (f"，失败 {fail_count}" if fail_count else ""))
        # P1-4：决策账户每日盯市。此前只有 VIP 账户在 job_vip_project 里重估，决策中心 sim 持仓的
        # market_value/weight 停在最后一次成交那天（实测 10-23 之后 5 个交易日未更新），
        # L2 缺口与 L4 定股都在拿陈旧市值算仓位，等于用旧价格做新决策。
        try:
            await _remark_decision_positions(market)
        except Exception as e:  # noqa: BLE001 —— 盯市失败不得影响行情任务本身
            logger.warning("决策账户盯市失败 (%s): %s", market, e)
        return results
    except Exception as e:
        logger.error("Price update (%s/global) failed: %s", market, e)
        _oplog("", "行情自动更新(全局)", market=market, error=str(e))
        return {}


async def _remark_decision_positions(market: str) -> int:
    """P1-4：按最新收盘价重估各用户「决策中心」模拟账户持仓，并重算权益。

    只碰 account_ref='' 的决策账户（VIP 子账户由 job_vip_project 自己重估，互不干扰）。
    价格已由 job_price_update 落库，这里只读快照，不再联网。
    """
    from bottleneck_hunter.watchlist.trade_executor import _recalc_account

    touched = 0
    for _uid, store, _budget in _iter_users("decision_remark"):
        wl = store.for_market(market)
        try:
            account = wl.get_sim_account("")
            if not account:
                continue
            positions = [p for p in wl.get_sim_positions(account["id"]) if p.get("shares", 0) > 0]
            changed = False
            for p in positions:
                snap = wl.get_latest_snapshot(p["ticker"]) or {}
                px = snap.get("close")
                if not px or float(px) <= 0:
                    continue
                if abs(float(px) - float(p.get("current_price") or 0)) < 1e-9:
                    continue
                wl.update_sim_position(
                    p["id"], current_price=float(px),
                    market_value=round(float(p["shares"]) * float(px), 2),
                    unrealized_pnl=round(float(p["shares"]) * (float(px) - float(p.get("avg_cost") or 0)), 2),
                )
                changed = True
            if changed:
                _recalc_account(wl, account["id"])
                touched += 1
        except Exception as e:  # noqa: BLE001 —— 单用户失败不影响其他用户
            logger.warning("决策账户盯市失败 (user=%s): %s", str(_uid)[:8], e)
    if touched:
        logger.info("决策账户盯市 (%s): %d 个账户已按最新收盘价重估", market, touched)
    return touched


async def job_vip_project(market: str = "us_stock") -> None:
    """VIP 每日系统推算：各用户各可见账户按最新收盘价重估股票市值，写推算层 + 账户日志（多用户）。

    推算层与月结单真值层物理隔离、标注待校准，仅供账户页展示，绝不进入决策。
    行情来自当日盘后价格更新(job_price_update)，故本任务排在盘后价格任务之后。
    """
    from bottleneck_hunter.vip import projection
    for uid, store, _budget in _iter_users("vip_project"):
        wl = store.for_market(market)
        try:
            accounts = wl.list_vip_accounts(include_hidden_default=False)
            if not accounts:
                continue
            # 补价：VIP 私仓/衍生品标的里「观察池没有」的美股 ticker 当日无价源，
            # 先喂进价格管线补齐当日收盘价，再重估，否则只能 carry-forward。
            try:
                need = projection.collect_priceable_symbols(wl, market)
                if need:
                    from bottleneck_hunter.watchlist.price_pipeline import fetch_price_batch
                    await fetch_price_batch(sorted(need), wl, market=market)
                    logger.info("VIP 补价 (%s/user=%s): %d 只", market, uid[:8] if uid else "-", len(need))
            except Exception as e:  # noqa: BLE001
                logger.warning("VIP 补价失败 (%s/user=%s): %s", market, uid[:8] if uid else "-", e)
            n_acct = 0
            for acct in accounts:
                ref = (acct.get("account_ref") or "").strip()
                if not ref:
                    continue
                try:
                    res = projection.project_stock_mtm(wl, ref)
                    if res.get("n_priced") or res.get("n_skipped"):
                        n_acct += 1
                except Exception as e:  # noqa: BLE001
                    logger.error("VIP 推算失败 (%s/user=%s/acct=%s): %s", market, uid[:8] if uid else "-", ref, e)
                try:
                    projection.project_derivative_accrual(wl, ref)
                except Exception as e:  # noqa: BLE001
                    logger.error("VIP 衍生品推算失败 (%s/user=%s/acct=%s): %s", market, uid[:8] if uid else "-", ref, e)
            if n_acct:
                _oplog(uid, "VIP 每日推算", market=market, detail=f"{n_acct} 个账户已按最新收盘价重估（待校准）")
        except Exception as e:  # noqa: BLE001
            logger.error("VIP 推算任务失败 (%s/user=%s): %s", market, uid[:8] if uid else "global", e)
            _oplog(uid, "VIP 每日推算", market=market, error=str(e))


async def job_daily_scan(market: str = "us_stock") -> dict:
    """每日扫描。

    全局段(客观免费、落共享层、只受全局总开关)：新闻(免费源) + market_news + SEC(美股) + 公告(A股)。
    每用户段(keyed_data 门控、各自 Key)：options(polygon 付费，美股)。
    """
    all_results: dict[str, dict] = {}

    # ── 全局段：全体并集一次拉取 ──────────────────────────────
    store = _global_store()
    if store is not None:
        tickers = store.get_tickers_by_market().get(market, [])
        if tickers:
            logger.info("Daily scan (%s/global) starting for %d tickers(并集)", market, len(tickers))
            results: dict[str, dict] = {"news": {}}
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

            # News（免费源，无 LLM）
            try:
                store.update_pipeline_status("news", last_status="running", stocks_total=len(tickers))
                from bottleneck_hunter.watchlist.news_pipeline import fetch_news_batch
                news_results = await fetch_news_batch(tickers, store, market=market)
                results["news"] = news_results
                ok_count = sum(1 for v in news_results.values() if isinstance(v, int) and v >= 0)
                fail_count = sum(1 for v in news_results.values() if isinstance(v, int) and v < 0)
                status = "success" if fail_count == 0 else ("partial" if ok_count > 0 else "error")
                store.update_pipeline_status(
                    "news", last_run_at=now_iso, last_status=status,
                    last_error=(f"{fail_count}/{len(news_results)} tickers failed" if fail_count else ""),
                    stocks_processed=ok_count, stocks_total=len(tickers))
            except Exception as e:
                store.update_pipeline_status("news", last_status="error", last_error=str(e))
                logger.error("News scan (%s/global) failed: %s", market, e)

            # 市场/主题级新闻（供 L1 宏观读库）
            try:
                from bottleneck_hunter.watchlist.news_pipeline import refresh_market_news
                mkt_n = await refresh_market_news(store, market)
                logger.info("Market news (%s/global): %d 条已落库", market, mkt_n)
            except Exception as e:
                logger.warning("Market news scan (%s/global) failed: %s", market, e)

            # SEC（美股，EDGAR 免费）
            if market == "us_stock":
                try:
                    store.update_pipeline_status("sec", last_status="running", stocks_total=len(tickers))
                    from bottleneck_hunter.watchlist.sec_pipeline import fetch_sec_batch
                    sec_results = await fetch_sec_batch(tickers, store)
                    results["sec"] = sec_results
                    ok_count = sum(1 for v in sec_results.values() if isinstance(v, dict) and v.get("filings", 0) >= 0)
                    fail_count = len(sec_results) - ok_count
                    status = "success" if fail_count == 0 else ("partial" if ok_count > 0 else "error")
                    store.update_pipeline_status(
                        "sec", last_run_at=now_iso, last_status=status,
                        last_error=(f"{fail_count}/{len(sec_results)} tickers failed" if fail_count else ""),
                        stocks_processed=ok_count, stocks_total=len(tickers))
                except Exception as e:
                    store.update_pipeline_status("sec", last_status="error", last_error=str(e))
                    logger.error("SEC scan (%s/global) failed: %s", market, e)

            # A 股公告（akshare 免费，对标 SEC）
            if market == "a_stock":
                try:
                    store.update_pipeline_status("notice", last_status="running", stocks_total=len(tickers))
                    from bottleneck_hunter.watchlist.notice_pipeline import fetch_notice_batch
                    notice_results = await fetch_notice_batch(tickers, store)
                    results["notice"] = notice_results
                    ok_count = sum(1 for v in notice_results.values() if isinstance(v, dict) and v.get("filings", 0) >= 0)
                    fail_count = sum(1 for v in notice_results.values() if isinstance(v, dict) and v.get("filings", 0) < 0)
                    status = "success" if fail_count == 0 else ("partial" if ok_count > 0 else "error")
                    store.update_pipeline_status(
                        "notice", last_run_at=now_iso, last_status=status,
                        last_error=(f"{fail_count}/{len(notice_results)} tickers failed" if fail_count else ""),
                        stocks_processed=ok_count, stocks_total=len(tickers))
                except Exception as e:
                    store.update_pipeline_status("notice", last_status="error", last_error=str(e))
                    logger.error("A-stock notice scan (global) failed: %s", e)

            logger.info("Daily scan (%s/global) complete: %d 并集票", market, len(tickers))
            all_results.update(results)

    # ── 每用户段：options（polygon 付费 keyed，各自 Key，keyed_data 门控）──
    if market == "us_stock":
        for uid, ustore, _budget in _iter_users("keyed_data"):
            try:
                us_tickers = ustore.get_tickers_by_market().get("us_stock", [])
                if not us_tickers:
                    continue
                ustore.update_pipeline_status("options", last_status="running", stocks_total=len(us_tickers))
                from bottleneck_hunter.watchlist.options_pipeline import fetch_options_batch
                opt_results = await fetch_options_batch(us_tickers, ustore)
                ok_count = sum(1 for v in opt_results.values() if v in ("ok", "no_data"))
                fail_count = sum(1 for v in opt_results.values() if isinstance(v, str) and v.startswith("error"))
                status = "success" if fail_count == 0 else ("partial" if ok_count > 0 else "error")
                ustore.update_pipeline_status(
                    "options", last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    last_status=status,
                    last_error=(f"{fail_count}/{len(opt_results)} tickers failed" if fail_count else ""),
                    stocks_processed=ok_count, stocks_total=len(us_tickers))
            except Exception as e:
                ustore.update_pipeline_status("options", last_status="error", last_error=str(e))
                logger.error("Options scan (user=%s) failed: %s", uid[:8] if uid else "global", e)

    return all_results


# ---------------------------------------------------------------------------
# Manual triggers
# ---------------------------------------------------------------------------

async def run_manual_refresh(pipeline: str | None = None, user_store: WatchlistStore | None = None,
                             market: str | None = None):
    """Manual trigger for one or all pipelines. Yields SSE events.

    如果传入 user_store，则只刷新该用户的数据；否则用全局 store。
    传入 market 时只刷新该市场：仅处理该市场的标的，且 SEC/期权/机构（美股专属）与
    A股公告（A股专属）按市场跳过——避免刷新 A股 时误触 sec.gov 等美股数据源。
    """
    store = user_store or _wl_store
    budget = BudgetTracker(store) if store else None

    def _sse(event: str, **data):
        return {"event": event, "data": json.dumps(data, ensure_ascii=False)}

    yield _sse("refresh_start", pipeline=pipeline or "all")

    if not store:
        yield _sse("refresh_done", pipeline=pipeline or "all")
        return

    by_market = store.get_tickers_by_market()
    # 按请求市场收敛（None = 全部，兼容旧行为）
    target_markets = {market: by_market.get(market, [])} if market else by_market
    _do_us = market in (None, "us_stock")   # 美股专属步骤是否执行
    _do_cn = market in (None, "a_stock")     # A股专属步骤是否执行

    if pipeline is None or pipeline == "price":
        yield _sse("step_start", step="price", message="正在更新价格数据...")
        total_ok = 0
        total_count = 0
        for mkt, tickers in target_markets.items():
            if not tickers:
                continue
            from bottleneck_hunter.watchlist.price_pipeline import fetch_price_batch
            result = await fetch_price_batch(tickers, store, market=mkt)
            total_ok += sum(1 for v in result.values() if v == "ok")
            total_count += len(result)
        store.update_pipeline_status(
            "price",
            last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            last_status="success",
            stocks_processed=total_ok,
            stocks_total=total_count,
        )
        yield _sse("step_done", step="price", message=f"价格更新完成: {total_ok}/{total_count}")

    if pipeline is None or pipeline == "news":
        yield _sse("step_start", step="news", message="正在抓取新闻...")
        total_news = 0
        for mkt, tickers in target_markets.items():
            if not tickers:
                continue
            from bottleneck_hunter.watchlist.news_pipeline import fetch_news_batch
            result = await fetch_news_batch(tickers, store, budget=budget, market=mkt)
            total_news += sum(result.values())
        yield _sse("step_done", step="news", message=f"新闻抓取完成: {total_news} 条")

    if (pipeline is None or pipeline == "sec") and _do_us:
        yield _sse("step_start", step="sec", message="正在查询 SEC 文件...")
        us_tickers = by_market.get("us_stock", [])
        if us_tickers:
            from bottleneck_hunter.watchlist.sec_pipeline import fetch_sec_batch
            result = await fetch_sec_batch(us_tickers, store)
            total_filings = sum(v.get("filings", 0) for v in result.values())
            yield _sse("step_done", step="sec", message=f"SEC 查询完成: {total_filings} 份文件")
        else:
            yield _sse("step_done", step="sec", message="无美股标的，跳过 SEC")

    if (pipeline is None or pipeline == "options") and _do_us:
        yield _sse("step_start", step="options", message="正在分析期权数据...")
        us_tickers = by_market.get("us_stock", [])
        if us_tickers:
            from bottleneck_hunter.watchlist.options_pipeline import fetch_options_batch
            result = await fetch_options_batch(us_tickers, store)
            ok = sum(1 for v in result.values() if v == "ok")
            yield _sse("step_done", step="options", message=f"期权分析完成: {ok}/{len(result)}")
        else:
            yield _sse("step_done", step="options", message="无美股标的，跳过期权")

    if (pipeline is None or pipeline == "notice") and _do_cn:
        yield _sse("step_start", step="notice", message="正在查询 A 股公告...")
        cn_tickers = by_market.get("a_stock", [])
        if cn_tickers:
            from bottleneck_hunter.watchlist.notice_pipeline import fetch_notice_batch
            result = await fetch_notice_batch(cn_tickers, store)
            total_filings = sum(v.get("filings", 0) for v in result.values())
            yield _sse("step_done", step="notice", message=f"A 股公告查询完成: {total_filings} 条")
        else:
            yield _sse("step_done", step="notice", message="无 A 股标的，跳过公告")

    # P0: 全量手刷(pipeline=None)不再扇出机构/评级——它们是季度级(13F)/周级(评级)数据，
    # 却是 yfinance 最易 429 的两个接口。几十票×2接口齐发把自己限流(09:00 尖峰根因)。
    # 交给周更 job_institutional_update(全局并集、错峰)。仅显式 pipeline=="institutional" 才手动强刷。
    if pipeline == "institutional":
        yield _sse("step_start", step="institutional", message="正在获取机构持仓与分析师评级...")
        us_tickers = by_market.get("us_stock", []) if _do_us else []
        a_tickers = by_market.get("a_stock", []) if _do_cn else []
        if us_tickers or a_tickers:
            from bottleneck_hunter.watchlist.institutional_pipeline import (
                fetch_analyst_batch,
                fetch_astock_holders_batch,
                fetch_institutional_batch,
            )
            inst_result = await fetch_institutional_batch(us_tickers, store)
            analyst_result = await fetch_analyst_batch(us_tickers, store)
            a_result = await fetch_astock_holders_batch(a_tickers, store)
            ok_inst = sum(1 for v in inst_result.values() if v == "ok")
            ok_analyst = sum(1 for v in analyst_result.values() if v == "ok")
            ok_a = sum(1 for v in a_result.values() if v == "ok")
            msg = f"美股机构 {ok_inst}/{len(inst_result)}, 评级 {ok_analyst}/{len(analyst_result)}"
            if a_tickers:
                msg += f", A股股东 {ok_a}/{len(a_result)}"
            yield _sse("step_done", step="institutional", message=msg)
        else:
            yield _sse("step_done", step="institutional", message="无标的，跳过机构持仓")

    yield _sse("refresh_done", pipeline=pipeline or "all")


# ---------------------------------------------------------------------------
# Status query
# ---------------------------------------------------------------------------

def get_job_statuses() -> list[dict]:
    """Return scheduled job statuses."""
    if not _scheduler:
        return []
    jobs = []
    for job in _scheduler.get_jobs():
        next_run = job.next_run_time
        jobs.append({
            "id": job.id,
            "name": job.name,
            "next_run_at": next_run.isoformat() if next_run else None,
        })
    return jobs


# ---------------------------------------------------------------------------
# SSE drain helper (for background scheduled jobs)
# ---------------------------------------------------------------------------

async def _drain_sse(gen: AsyncGenerator, summary: dict | None = None) -> bool:
    """消费 SSE AsyncGenerator 到底，仅记录关键事件。

    返回 had_fatal：本次是否出现「无可用 LLM」致命中断（整条决策链因 LLM 全不可用而未产出）。
    决策类 job 据此把假成功心跳翻成 error → 触发守卫超期/异常补跑（否则静默 success 掩盖停摆，
    正是生产 57 天冻结事故的第二根因）。非决策类 caller 忽略返回值即可，行为不变。

    summary：可选，传入 `decision_report.empty_summary()` 的 dict 时，会把本轮决策的终态事实
    （L4 是否产出 / 是否被质量门红灯阻断 / L4 提前返回的原话）就地累加进去，供
    `decision_report.report_daily_decision` 生成「每日决策回执」——否则用户只能看到一条
    success，分不清「正常运行但没操作」和「被闸门拦下没产出」。
    """
    had_fatal = False
    async for evt in gen:
        data = evt.get("data", {})
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                continue
        if isinstance(data, dict):
            event_type = data.get("event", evt.get("event", ""))
            if summary is not None:
                try:
                    from bottleneck_hunter.watchlist.decision_report import summarize_event

                    summarize_event({**data, "event": event_type}, summary)
                except Exception:  # noqa: BLE001 —— 回执统计绝不拖垮决策
                    pass
            if "error" in event_type:
                logger.warning("Scheduled task SSE error: %s", data)
                if "无可用 LLM" in str(data.get("error", "")):
                    had_fatal = True
            elif "done" in event_type:
                logger.info("Scheduled task completed: %s", data.get("message", ""))
    return had_fatal


# ---------------------------------------------------------------------------
# Decision automation jobs
# ---------------------------------------------------------------------------

async def job_macro_update() -> None:
    """定时采集宏观数据（VIX/美债/DXY/北向资金等），存入 macro_snapshots 表。"""
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not is_global_enabled(_auth_store):
        logger.info("自动更新全局总开关关闭，跳过宏观数据更新")
        return
    try:
        from bottleneck_hunter.watchlist.macro_data import fetch_macro_data
        if not _wl_store:
            return
        store = _wl_store
        by_market = store.get_tickers_by_market()
        markets = list(by_market.keys()) or ["us_stock"]
        result = await fetch_macro_data(store, markets)
        logger.info("Macro update completed: %d indicators fetched", len(result))
    except Exception as e:
        # ponytail: 须 re-raise 置 error 心跳，守卫下轮补跑。fetch_macro_data 内部对软失败已有缓存兜底，
        # 能抵达此处的必是真异常（无缓存可用），恒吞成 success 会让守卫永远看不到宏观采集已坏。
        logger.error("Macro update failed: %s", e)
        raise


async def job_daily_decision(market: str = "us_stock") -> None:
    """每日自动决策：运行完整 L1→L4→投委会流程（多用户）。

    ponytail: 跑完必须落一条「每日决策回执」（report_daily_decision），因为本函数原先只把
    「无可用 LLM」当失败，导致「质量门红灯阻断 L4」「无 L3 战术计划」等零产出形态一律记成
    success +「N 只标的完成 L1→L4+投委会」，用户看到 success 却连续多日没有任何执行方案
    （生产实测：美股 L4 因此静默停摆多日）。回执里「✅ 运行正常·本次无操作」与「⛔ 被阻断」
    文案刻意不同，就是让这两件事不可能再被看混。
    """
    # ponytail: had_fatal 须循环外累积、末尾统一抛错——若在 per-user try 内 raise，会被本函数
    # 自己的 except 立刻吞掉，job 心跳恒 success，守卫「据 error 心跳补跑」机制形同虚设（曾如此）。
    fatal_users: list[str] = []
    blocked_users: list[str] = []
    for uid, store, budget in _iter_users("daily_decision"):
        try:
            by_market = store.get_tickers_by_market()
            tickers = by_market.get(market, [])
            if not tickers:
                continue

            label = f"user={uid[:8]}" if uid else "global"
            logger.info("Daily decision (%s/%s) starting for %d tickers", market, label, len(tickers))
            from bottleneck_hunter.watchlist.decision_engine import run_daily_decision
            from bottleneck_hunter.watchlist.decision_report import (
                empty_summary,
                report_daily_decision,
            )

            summary = empty_summary()
            had_fatal = await _drain_sse(
                run_daily_decision(store, budget, scope="full", market=market), summary
            )
            if had_fatal:
                # 决策链无可用 LLM＝该用户未完成刷新：记 oplog + 标记，待循环末尾统一抛错（勿在此 raise）。
                fatal_users.append(label)
                _oplog(uid, "日常决策", market=market, error=f"{market} 决策链无可用 LLM")
                continue
            logger.info("Daily decision (%s/%s) completed", market, label)
            # 每日决策回执：区分「跑了但没操作」「被质量门阻断」「没跑到 L4」，不再一律记 success。
            report_daily_decision(uid, market, summary, ticker_count=len(tickers))
            if summary.get("quality_blocked"):
                blocked_users.append(label)
        except Exception as e:
            logger.error("Daily decision (%s/user=%s) failed: %s", market, uid[:8] if uid else "global", e)
            _oplog(uid, "日常决策", market=market, error=str(e))
    if blocked_users:
        # 质量门红灯＝本次未产出任何新建执行方案。**刻意不抛错**：红灯是「数据过期/仓位超限」
        # 这类正常守卫，抛错会触发守卫补跑而补跑同样被拦，只会刷屏；但必须留痕，
        # 否则运维在心跳里看不到「已连续 N 天被阻断」。
        logger.warning("日常决策被质量门阻断（%s）：用户 %s", market, ", ".join(blocked_users))
    if fatal_users:
        # 各用户已各自跑完（隔离保留），但存在「无 LLM 未完成」→ 抛错置 job 心跳 error，守卫下轮补跑。
        raise RuntimeError(f"日常决策未完成：{market} 决策链无可用 LLM（用户 {', '.join(fatal_users)}）")


async def job_catalyst_scan() -> None:
    """催化剂扫描：清理过期 + 检测新催化剂（多用户）。"""
    for uid, store, budget in _iter_users("catalyst"):
        try:
            label = f"user={uid[:8]}" if uid else "global"
            if store.is_low_ai_traffic():
                # 省流模式：只做无 LLM 的过期清理，跳过 detect/judge 两类 LLM 判定。
                # 催化剂是「锦上添花」的辅助信号，缺一轮不影响 L1-L4。
                from bottleneck_hunter.watchlist.catalyst_monitor import check_catalyst_expiry

                await _drain_sse(check_catalyst_expiry(store))
                logger.info("Catalyst scan (%s): 省流模式，跳过 LLM 判定", label)
                continue
            logger.info("Catalyst scan (%s) starting", label)
            from bottleneck_hunter.watchlist.catalyst_monitor import (
                check_catalyst_expiry,
                detect_catalysts,
                judge_expired_catalysts,
            )
            await _drain_sse(check_catalyst_expiry(store))
            await _drain_sse(judge_expired_catalysts(store))
            await _drain_sse(detect_catalysts(store, budget))
            logger.info("Catalyst scan (%s) completed", label)
            _oplog(uid, "催化剂扫描", detail="已检测新催化剂并清理过期项")
        except Exception as e:
            logger.error("Catalyst scan (user=%s) failed: %s", uid[:8] if uid else "global", e)
            _oplog(uid, "催化剂扫描", error=str(e))


def _gangtise_catalyst_meta(cat_row: dict, ann_row: dict) -> tuple:
    """把日历/公告条目映射成 create_catalyst 的字段（催化剂类型/影响/方向/源类）。二选一传，另一 {}。"""
    if cat_row:
        c = cat_row.get("category", "")
        title = cat_row.get("title") or {
            "performanceForecast": "业绩预告", "performanceExpress": "业绩快报",
            "performanceAnnouncement": "定期报告",
        }.get(c, "财报事件")
        return (title, "earnings", cat_row.get("publish_date") or None, "earnings")
    title = ann_row.get("title") or ann_row.get("primary_category") or "公司公告"
    return (title[:120], "event", ann_row.get("publish_date") or None, "corporate")


def _gangtise_catalyst_run() -> dict:
    """系统级 worker（同步，内部 requests 阻塞）：用 Gangtise 财报日历 + 公告为观察池全量标的补催化剂。

    抄 job_macro_update 的 _wl_store/_auth_store 直连写法。取数走受控全局 key（admin 授权），
    落库按标的所属用户/市场 for_user(uid).for_market(market)。按 securityCode+expected_date+type 幂等。
    """
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not _wl_store or not is_global_enabled(_auth_store):
        return {"created": 0, "skipped": "disabled"}

    from datetime import timedelta

    from bottleneck_hunter.data_provider.data_source_catalog import resolve_gangtise_credentials
    from bottleneck_hunter.data_provider.gangtise_client import (
        GangtiseError,
        fetch_announcements,
        fetch_performance_calendar,
    )
    creds = resolve_gangtise_credentials("")  # 受控全局：admin 双开关授权（缺则 None → 不跑）
    if not creds:
        return {"created": 0, "skipped": "no_gangtise_key"}
    ak, sk = creds

    today = datetime.now(_TZ_CN).date()
    cal_end = (today + timedelta(days=45)).isoformat()      # 未来 45 日财报日历
    ann_start = (today - timedelta(days=30)).isoformat()    # 近 30 日公告
    today_s, ann_end = today.isoformat(), today.isoformat()

    user_ids = _auth_store.list_active_user_ids() if _auth_store else [""]
    created = 0
    for uid in (user_ids or [""]):
        for market in ("a_stock", "us_stock"):
            store = _wl_store.for_user(uid).for_market(market) if uid else _wl_store.for_market(market)
            try:
                entries = store.list_all()
            except Exception as e:  # noqa: BLE001
                logger.debug("gangtise catalyst: list_all(%s/%s) 失败: %s", uid[:8] if uid else "-", market, e)
                continue
            if not entries:
                continue
            code_to_entry = {}  # securityCode → (entry_id, ticker)
            from bottleneck_hunter.data_provider.gangtise_client import _sec_code
            for e in entries:
                code_to_entry[_sec_code(e["ticker"], market)] = (e["id"], e["ticker"])

            # ① 财报日历（一次批量拉本市场全部观察标的）
            try:
                cal = fetch_performance_calendar(ak, sk, [market], today_s, cal_end,
                                                 securities=list(code_to_entry.keys()))
            except GangtiseError as ex:
                logger.warning("gangtise 日历取数失败(%s): %s", market, ex)
                cal = []
            for row in cal:
                for code in (row.get("security_codes") or []):
                    hit = code_to_entry.get(str(code).upper())
                    if not hit:
                        continue
                    created += _upsert_catalyst(store, hit[0], hit[1], _gangtise_catalyst_meta(row, {}))

            # ② 公告（逐标的，A股毫秒时间戳/美股字符串时间戳）
            for code, (entry_id, ticker) in code_to_entry.items():
                try:
                    anns = fetch_announcements(ak, sk, market, ticker, ann_start, ann_end)
                except GangtiseError as ex:
                    logger.debug("gangtise 公告取数失败(%s/%s): %s", market, ticker, ex)
                    continue
                for row in anns[:10]:  # 每标的至多取近 10 条，避免催化剂表被公告淹没
                    created += _upsert_catalyst(store, entry_id, ticker, _gangtise_catalyst_meta({}, row))

    if created:
        logger.info("Gangtise 催化剂补给完成：新增 %d 条", created)
    return {"created": created}


async def job_gangtise_catalyst() -> None:
    """系统级 job：Gangtise 财报日历+公告催化剂补给。requests 阻塞 → to_thread。"""
    import asyncio as _asyncio
    if not _wl_store:
        return
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not is_global_enabled(_auth_store):
        logger.info("自动更新全局总开关关闭，跳过 Gangtise 催化剂补给")
        return
    await _asyncio.to_thread(_gangtise_catalyst_run)


def _upsert_catalyst(store, entry_id: str, ticker: str, meta: tuple) -> int:
    """按 (title, expected_date, type) 幂等落一条 Gangtise 催化剂；已存在返回 0，新建返回 1。"""
    title, ctype, expected_date, source_cat = meta
    if not title:
        return 0
    existing = store.get_catalysts_for_entry(entry_id, active_only=True)
    for c in existing:  # 幂等：同标的下 同标题+同预期日+同类型 视为同一催化剂
        if c.get("title") == title and (c.get("expected_date") or None) == expected_date \
                and c.get("catalyst_type") == ctype:
            return 0
    store.create_catalyst(
        entry_id=entry_id, ticker=ticker, title=title, catalyst_type=ctype,
        description="来源：Gangtise", expected_date=expected_date,
        impact_level="medium", confidence=6, source_category=source_cat,
        impact_color="yellow", direction="neutral",
    )
    return 1


async def job_weekly_strategy(market: str = "us_stock") -> None:
    """每周策略刷新：L1 宏观策略 + L2 组合策略（多用户）。"""
    # ponytail: 同 job_daily_decision——had_fatal 须循环外累积、末尾统一抛错，勿在 try 内 raise 被自己吞掉。
    fatal_users: list[str] = []
    for uid, store, budget in _iter_users("weekly_strategy"):
        try:
            label = f"user={uid[:8]}" if uid else "global"
            logger.info("Weekly strategy refresh (%s/%s) starting", market, label)
            from bottleneck_hunter.watchlist.decision_engine import run_macro_strategy, run_strategic_plan
            f1 = await _drain_sse(run_macro_strategy(store, budget, market=market))
            f2 = await _drain_sse(run_strategic_plan(store, budget, market=market))
            if f1 or f2:
                # L1/L2 无可用 LLM＝周更未完成：记 oplog + 标记，待循环末尾统一抛错（否则 L2 陈旧冻结 L3/L4）。
                fatal_users.append(label)
                _oplog(uid, "每周策略刷新", market=market, error=f"{market} L1/L2 决策链无可用 LLM")
                continue
            logger.info("Weekly strategy refresh (%s/%s) completed", market, label)
            _oplog(uid, "每周策略刷新", market=market, detail="L1 宏观 + L2 组合策略已更新")
        except Exception as e:
            logger.error("Weekly strategy refresh (%s/user=%s) failed: %s", market, uid[:8] if uid else "global", e)
            _oplog(uid, "每周策略刷新", market=market, error=str(e))
    if fatal_users:
        # 各用户已各自跑完（隔离保留），但存在「无 LLM 未完成」→ 抛错置 job 心跳 error，守卫下轮补跑。
        raise RuntimeError(f"每周策略未完成：{market} L1/L2 决策链无可用 LLM（用户 {', '.join(fatal_users)}）")


async def job_settle_decision_runs() -> None:
    """决策运行台账：给到期（T+5）的记录回填结果（多用户、双市场）。

    与 job_auto_review 的区别：那个按「每笔卖出」复盘，这个按「每轮决策」复盘——
    回答的是"那天的方法论有没有把仓位带到目标附近"，而不是单票对错。
    """
    from bottleneck_hunter.watchlist.decision_engine import settle_decision_runs

    total = 0
    for uid, store, _budget in _iter_users("decision_run_settle"):
        for market in ("a_stock", "us_stock"):
            try:
                n = settle_decision_runs(store.for_market(market))
                if n:
                    _oplog(uid, "决策运行结算", market=market, detail=f"回填 {n} 条到期决策记录")
                total += n
            except Exception as e:  # noqa: BLE001 —— 单市场失败不影响另一个
                logger.warning("决策运行结算失败 (%s/user=%s): %s", market, str(uid)[:8], e)
    if total:
        logger.info("决策运行台账：本次回填 %d 条", total)


async def job_auto_review(market: str = "us_stock") -> None:
    """自动复盘：批量复盘未复盘的卖出交易（多用户）。"""
    for uid, store, budget in _iter_users("auto_review"):
        try:
            label = f"user={uid[:8]}" if uid else "global"
            market_store = store.for_market(market)
            unreviewed = market_store.get_trades_without_review()
            if not unreviewed:
                logger.debug("Auto review (%s) skipped — no unreviewed trades", label)
                continue
            if store.is_low_ai_traffic():
                # 省流模式：卖出复盘/偏好学习是自进化输入，但不是决策必需——缺几轮不影响交易，
                # 交易记录仍在，关闭期间不丢数据，恢复后照常补复盘。
                logger.info("Auto review (%s): 省流模式，暂缓 %d 笔复盘", label, len(unreviewed))
                continue
            logger.info("Auto review (%s) starting — %d unreviewed sell trades", label, len(unreviewed))
            from bottleneck_hunter.watchlist.trade_reviewer import run_batch_review
            reviewed_count = 0
            error_count = 0
            async for evt in run_batch_review(market_store, budget):
                data = evt.get("data", {})
                event_name = data.get("event", "")
                if event_name == "review_done":
                    reviewed_count += 1
                    logger.info("Auto review (%s) — %s 复盘完成 (%d/%d)",
                                label, data.get("ticker", "?"), reviewed_count, len(unreviewed))
                elif event_name == "review_error":
                    error_count += 1
                    logger.warning("Auto review (%s) — %s 复盘失败: %s",
                                   label, data.get("ticker", "?"), data.get("error", "unknown"))
            logger.info("Auto review (%s) completed — reviewed=%d, errors=%d, total=%d",
                        label, reviewed_count, error_count, len(unreviewed))
        except Exception as e:
            logger.error("Auto review (user=%s) failed: %s", uid[:8] if uid else "global", e)

    # P3.1 机会成本扫描（踏空/错误持有），与复盘同周期运行
    for uid, store, budget in _iter_users("auto_review"):
        try:
            from bottleneck_hunter.watchlist.trade_reviewer import scan_missed_opportunities
            async for evt in scan_missed_opportunities(store, market=market):
                data = evt.get("data", {})
                if data.get("event") == "missed_scan_done":
                    logger.info("机会成本扫描 (user=%s) — 发现 %d 条",
                                uid[:8] if uid else "global", data.get("found", 0))
        except Exception as e:
            logger.debug("机会成本扫描 (user=%s) 失败: %s", uid[:8] if uid else "global", e)

    # P1.6 用户偏好学习：从确认/拒绝历史归纳偏好写入 user_preferences，供 L4 参考。
    # 需累计足够样本才有意义（交易+反馈 ≥3），否则跳过避免噪声偏好。
    # 按市场 scope：偏好按市场隔离学习，A股/美股互不污染。
    for uid, store, budget in _iter_users("auto_review"):
        try:
            from bottleneck_hunter.watchlist.preference_learner import learn_preferences
            market_store = store.for_market(market)
            sample = len(market_store.get_sim_trades(limit=50)) + len(market_store.get_rejection_patterns(limit=50))
            if sample < 3:
                logger.debug("偏好学习 (user=%s) 跳过 — 样本不足 (%d<3)", uid[:8] if uid else "global", sample)
                continue
            prefs = learn_preferences(market_store)
            logger.info("偏好学习 (user=%s) 完成 — %d 项: %s",
                        uid[:8] if uid else "global", len(prefs), list(prefs.keys()))
        except Exception as e:
            logger.error("偏好学习 (user=%s) 失败: %s", uid[:8] if uid else "global", e)


async def job_vip_advice_review(market: str = "us_stock") -> None:
    """Phase 5b · VIP 建议复盘：把 C-1 打点的 pending 建议「再评即结」成准确率信号。

    advice-only，纯逻辑（读共享行情 + 结 model_accuracy 的 VIP 桶），绝不写 sim_*。
    跟随 VIP 每用户开关（vip_project 分类）。"""
    for uid, store, budget in _iter_users("vip_project"):
        try:
            label = f"user={uid[:8]}" if uid else "global"
            mstore = store.for_market(market)
            from bottleneck_hunter.vip.advice_review import review_pending_advice
            stats = review_pending_advice(mstore)
            if stats["reviewed"] or stats["no_price"]:
                logger.info("VIP 建议复盘 (%s/%s) 完成 — 结算 %d（对 %d）/ 无价跳过 %d",
                            market, label, stats["reviewed"], stats["correct"], stats["no_price"])
            else:
                logger.debug("VIP 建议复盘 (%s/%s) 跳过 — 无待结建议", market, label)
        except Exception as e:
            logger.error("VIP 建议复盘 (%s/user=%s) failed: %s", market, uid[:8] if uid else "global", e)


async def job_vip_strategy_review(market: str = "us_stock") -> None:
    """Phase 5c · VIP 组合策略复盘（月度）：先结上一轮经验卡片胜负，再为每个账户生成反思式复盘。

    单模型「首席复盘官」自我检讨 → 落 vip_strategy_reviews + 沉淀 vip_portfolio 经验卡片（回填 advisory）。
    advice-only，绝不写 sim_*。跟随 VIP 每用户开关（vip_project 分类）。"""
    from bottleneck_hunter.vip.strategy_review import (
        run_portfolio_strategy_review,
        score_prior_cards,
    )
    for uid, store, budget in _iter_users("vip_project"):
        wl = store.for_market(market)
        try:
            accounts = wl.list_vip_accounts(include_hidden_default=False)
        except Exception as e:  # noqa: BLE001
            logger.error("VIP 策略复盘取账户失败 (%s/user=%s): %s", market, uid[:8] if uid else "-", e)
            continue
        n_ok = 0
        for acct in accounts or []:
            ref = (acct.get("account_ref") or "").strip()
            if not ref:
                continue
            try:
                score_prior_cards(wl, ref)  # 先结上一轮卡片（区间命中率驱动贝叶斯自进化）
                out = await run_portfolio_strategy_review(wl, ref, user_id=uid, budget=budget)
                if out.get("review_id"):
                    n_ok += 1
            except Exception as e:  # noqa: BLE001
                logger.error("VIP 策略复盘失败 (%s/user=%s/acct=%s): %s",
                             market, uid[:8] if uid else "-", ref, e)
        if n_ok:
            _oplog(uid, "VIP 策略复盘", market=market, detail=f"{n_ok} 个账户已生成组合策略复盘 + 经验卡片")


async def job_institutional_update() -> None:
    """每周全局更新机构持仓 & 分析师评级（美股 yfinance 13F+评级 / A股 efinance 十大股东，均免费落共享层，只受全局总开关）。"""
    store = _global_store()
    if store is None:
        return
    by_market = store.get_tickers_by_market()
    us_tickers = by_market.get("us_stock", [])   # 全体并集
    a_tickers = by_market.get("a_stock", [])
    if not us_tickers and not a_tickers:
        return
    logger.info("Institutional update (global) starting: us=%d a=%d (并集)", len(us_tickers), len(a_tickers))
    store.update_pipeline_status("institutional", last_status="running",
                                 stocks_total=len(us_tickers) + len(a_tickers))
    try:
        from bottleneck_hunter.watchlist.institutional_pipeline import (
            fetch_analyst_batch,
            fetch_astock_holders_batch,
            fetch_institutional_batch,
        )
        inst_results = await fetch_institutional_batch(us_tickers, store)
        analyst_results = await fetch_analyst_batch(us_tickers, store)
        a_results = await fetch_astock_holders_batch(a_tickers, store)  # A股 efinance 股东
        ok_inst = sum(1 for v in inst_results.values() if v == "ok")
        ok_analyst = sum(1 for v in analyst_results.values() if v == "ok")
        ok_a = sum(1 for v in a_results.values() if v == "ok")
        total = len(us_tickers) + len(a_tickers)
        ok_total = ok_inst + ok_a
        fail_count = total - max(ok_total, ok_analyst)
        status = "success" if fail_count == 0 else ("partial" if (ok_total + ok_analyst) > 0 else "error")
        store.update_pipeline_status(
            "institutional",
            last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            last_status=status,
            last_error=(f"us_inst: {ok_inst}/{len(us_tickers)}, analyst: {ok_analyst}/{len(us_tickers)}, "
                        f"a_holders: {ok_a}/{len(a_tickers)}" if fail_count else ""),
            stocks_processed=max(ok_total, ok_analyst), stocks_total=total,
        )
        logger.info("Institutional update (global) done: us_inst %d/%d, analyst %d/%d, a_holders %d/%d",
                    ok_inst, len(us_tickers), ok_analyst, len(us_tickers), ok_a, len(a_tickers))
    except Exception as e:
        store.update_pipeline_status("institutional", last_status="error", last_error=str(e))
        logger.error("Institutional update (global) failed: %s", e)


async def job_earnings_update(market: str = "us_stock") -> None:
    """周度更新财报数据（经 DataHub：FMP 美股含一致预期 / Tushare A股），填 earnings_reports。

    keyed 付费源(各用户自己的 Key)→ 每用户 keyed_data 门控。
    """
    for uid, store, budget in _iter_users("keyed_data"):
        try:
            by_market = store.get_tickers_by_market()
            tickers = by_market.get(market, [])
            if not tickers:
                continue
            label = f"user={uid[:8]}" if uid else "global"
            logger.info("Earnings update (%s/%s) starting for %d tickers", market, label, len(tickers))
            store.update_pipeline_status("earnings", last_status="running", stocks_total=len(tickers))

            from bottleneck_hunter.watchlist.earnings_pipeline import fetch_earnings_batch
            results = await fetch_earnings_batch(tickers, store, market=market, user_id=uid)
            ok = sum(1 for v in results.values() if v == "ok")
            total = len(tickers)
            status = "success" if ok == total else ("partial" if ok > 0 else "error")
            store.update_pipeline_status(
                "earnings",
                last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                last_status=status,
                last_error="" if ok == total else f"earnings: {ok}/{total}",
                stocks_processed=ok, stocks_total=total,
            )
            logger.info("Earnings update (%s/%s) done: %d/%d", market, label, ok, total)
        except Exception as e:
            logger.error("Earnings update (user=%s) failed: %s", uid[:8] if uid else "global", e)


async def job_datasource_report() -> None:
    """每日数据源健康巡检：对已配置的 testable 付费源做连通探测，落 pipeline_status(ds_health:*)。"""
    if not _wl_store:
        return
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not is_global_enabled(_auth_store):
        logger.info("自动更新全局总开关关闭，跳过数据源健康巡检")
        return
    import asyncio as _asyncio

    from bottleneck_hunter.data_provider.data_source_catalog import (
        get_catalog,
        probe_source,
        resolve_data_source_key,
    )
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for src in get_catalog():
        sid = src["id"]
        if not src.get("testable"):
            continue
        name = f"ds_health:{sid}"
        key = resolve_data_source_key(sid)
        if not key:
            _wl_store.update_pipeline_status(name, last_status="idle",
                                             last_error="未配置 Key", last_run_at=now_iso)
            continue
        try:
            ok, msg = await _asyncio.to_thread(probe_source, sid, key, "")
            _wl_store.update_pipeline_status(
                name, last_status="success" if ok else "error",
                last_error="" if ok else msg[:200], last_run_at=now_iso)
        except Exception as e:
            _wl_store.update_pipeline_status(name, last_status="error",
                                             last_error=str(e)[:200], last_run_at=now_iso)
    logger.info("Data-source health check completed")


async def job_model_calibration() -> None:
    """周度 AI 模型准确率校准。"""
    if not _wl_store:
        return
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not is_global_enabled(_auth_store):
        logger.info("自动更新全局总开关关闭，跳过模型准确率校准")
        return
    from bottleneck_hunter.watchlist.model_calibrator import ModelCalibrator

    user_ids = [(uid, f"user={uid[:8]}" if uid else "global")
                for uid, _store, _budget in _get_active_user_stores()]
    for uid, label in user_ids:
        try:
            store = _wl_store.for_user(uid) if uid else _wl_store
            calibrator = ModelCalibrator(store)
            for mkt in ("us_stock", "a_stock"):
                count = calibrator.recalibrate(market=mkt)
                logger.info("Model calibration (%s/%s): %d recalibrated", mkt, label, count)
        except Exception as e:
            logger.error("Model calibration (user=%s) failed: %s", uid[:8] if uid else "global", e)


# ── 模型能力分保鲜（每周）：对各用户已配、能力分已过期的模型重跑综合测试 ──
# 新鲜度 6 天 < 7 天周度间隔：上周刷过的模型本周必判过期→重测，确保每周一轮全量重评；
# 全局 cap 仍在，靠前用户吃满 cap 时靠后用户下周补上（周度轮换比月度更快追平）。
_CAP_REFRESH_STALE_DAYS = 6
_CAP_REFRESH_MAX_MODELS = 10    # 每次任务全局最多重测的模型数（防失控，真实 LLM 调用）


def _select_stale_models(uid: str, store, days: int = _CAP_REFRESH_STALE_DAYS) -> list[tuple[str, str]]:
    """返回该用户需要重测的 [(provider, model)]：已配 KEY 的 provider × 其默认模型，
    过滤掉 days 天内已测过的（按 model_capability_test.tested_at 判新鲜度）。"""
    from datetime import datetime, timedelta, timezone

    from bottleneck_hunter.llm_clients.factory import resolve_provider_model

    if not _auth_store:
        return []
    try:
        keyed = {k["provider"] for k in _auth_store.get_user_api_keys(uid)}
    except Exception:  # noqa: BLE001
        return []
    # 与 _now_iso() 一致：UTC + 秒级，保证与 tested_at 同格式可比
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    fresh = set()
    try:
        for r in store.get_test_results(user_id=uid):
            if (r.get("tested_at") or "") >= cutoff:
                fresh.add((r["provider"], r["model"]))
    except Exception:  # noqa: BLE001
        pass
    out = []
    for prov in sorted(keyed):
        model = resolve_provider_model(prov, uid)
        if model and (prov, model) not in fresh:
            out.append((prov, model))
    return out


async def job_model_capability_refresh() -> None:
    """每周：对各用户已配、且能力分已过期的模型重跑综合测试，刷新调度器的质量先验。

    这是「每周巡检」的重头——重测更新各 LLM 节点的能力分，即等于对全部节点做一轮自动评测；
    调度为动态选型（rank_providers 调用时读能力分/熔断/遥测），故能力分一刷新，下一次决策
    自动按新分重新分配，确保每个 LLM 节点都按最新能力被正确选用（见 health.rank_providers）。

    每次任务全局最多重测 _CAP_REFRESH_MAX_MODELS 个模型（防失控）。**发起真实 LLM 调用**，
    多重成本护栏：①自动更新全局总开关门控（admin 可一键停）②各用户自动更新主开关
    ③budget.can_spend 门控（已超月度预算的用户跳过）④全局封顶 10。_iter_users 设
    current_user → KEY 严格按用户。

    计费口径：本任务属**有上限的诊断类维护**（每周、封顶 10 个模型、多用 免费档 模型），
    其花费不写入 BudgetTracker 台账（不计入用户日/月使用量）；由上述 can_spend 前置门控
    与全局封顶共同兜底，不会失控。如需纳入硬预算，让 model_tester 回传 token 用量后
    在此 budget.record(...) 即可。
    """
    if not _wl_store or not _auth_store:
        return
    try:
        from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
        if not is_global_enabled(_auth_store):
            logger.info("自动更新全局总开关关闭，跳过模型能力分刷新")
            return
    except Exception as e:  # noqa: BLE001
        # 读开关失败 → **fail-closed**：宁可不刷新，也不在开关状态未知时发起真实付费调用
        logger.warning("读取全局总开关失败，安全起见跳过模型能力分刷新: %s", e)
        return

    from bottleneck_hunter.web.model_tester import run_comprehensive_test

    tested = 0
    # category="model_capability" → 遵守全局总开关 + 各用户自动更新主开关（关了自动更新的用户不被计费）
    for uid, store, budget in _iter_users("model_capability"):
        if tested >= _CAP_REFRESH_MAX_MODELS:
            break
        for prov, model in _select_stale_models(uid, store):
            if tested >= _CAP_REFRESH_MAX_MODELS:
                break
            if not budget.can_spend(estimated_tokens=6 * 1500, provider=prov):
                logger.info("用户 %s 预算不足，跳过其能力分刷新", uid[:8] if uid else "global")
                break   # 该用户预算耗尽 → 跳到下一用户
            try:
                results = await run_comprehensive_test(prov, model)
                for dim, res in results.items():
                    store.save_test_result(prov, model, dim, res.get("score", 0),
                                           json.dumps(res, ensure_ascii=False), user_id=uid)
                tested += 1
                logger.info("能力分已刷新: %s/%s (user=%s)", prov, model, uid[:8] if uid else "global")
            except Exception as e:  # noqa: BLE001
                logger.warning("能力分刷新失败 %s/%s: %s", prov, model, e)
    logger.info("模型能力分刷新完成：本次重测 %d 个模型", tested)


# ── LLM 节点每日智能巡检（req#1/#2）：探活各节点，异常自动屏蔽、恢复自动解禁 ──
_HEALTH_PROBE_CALLS = 3   # 恢复流量测试：顺序全过才解禁（与 /recover 一致，躲开偶发单次成功误解禁）
_PROBE_TIMEOUT = 60.0     # 单次探活超时（秒），与 /test/one、/recover 一致


async def _ping_provider(uid: str, provider: str, model: str, api_key: str) -> None:
    """对某用户某 provider/model 发一次真实调用，失败即抛异常（调用方分类）。严格用当前用户 Key。"""
    import asyncio as _asyncio

    from langchain_core.messages import HumanMessage

    from bottleneck_hunter.llm_clients.factory import create_llm
    # with_fallback=False 且非 record_only → 真正裸模型（不经 fallback 记账，本函数显式喂 provider_gate）
    llm = create_llm(provider, model, api_key=(api_key or None), user_id=uid, with_fallback=False)
    await _asyncio.wait_for(
        _asyncio.to_thread(lambda: llm.invoke([HumanMessage(content="ping")])),
        timeout=_PROBE_TIMEOUT,
    )


async def _probe_and_update_provider(uid: str, provider: str) -> bool:
    """对某用户某 provider 探活并据结果更新 provider_gate 持久熔断态。
    返回该节点「禁用态是否翻转」（新屏蔽 / 已解禁），供触发「重新分配」日志。

    - 当前已屏蔽 → 顺序 _HEALTH_PROBE_CALLS 次流量测试，全过才 clear（取消标记/解禁）；
    - 当前正常   → 单发探活，失败按 classify_reason 喂 record_result（认证/欠费 1 击禁、限流/超时累计）。
    动态调度使「翻转」即时生效：下一次 rank_providers 读到新熔断态自动重排候选，无需持久化重算。"""
    from bottleneck_hunter.llm_clients import provider_gate
    from bottleneck_hunter.llm_clients.factory import resolve_provider_model
    from bottleneck_hunter.web.user_api import resolve_user_api_key

    p = (provider or "").lower().strip()
    if not p:
        return False
    model = resolve_provider_model(p, uid)
    if not model:
        return False   # 没配模型 → 无从探活
    try:
        api_key = resolve_user_api_key(uid, p) or ""
    except Exception:  # noqa: BLE001
        api_key = ""

    was_disabled = provider_gate.is_disabled(uid, p)
    if was_disabled:
        for _ in range(_HEALTH_PROBE_CALLS):
            try:
                await _ping_provider(uid, p, model, api_key)
            except Exception:  # noqa: BLE001  任一次失败 → 保留禁用，不解除
                return False
        provider_gate.clear(uid, p)   # 全过 → 解禁（取消异常标记）
    else:
        try:
            await _ping_provider(uid, p, model, api_key)
            provider_gate.record_result(uid, p, ok=True, model=model)
        except Exception as e:  # noqa: BLE001
            from bottleneck_hunter.llm_clients.fallback import classify_reason
            provider_gate.record_result(uid, p, ok=False, reason=classify_reason(e), model=model)

    return was_disabled != provider_gate.is_disabled(uid, p)


async def job_llm_key_health() -> None:
    """每日 LLM 节点智能巡检（req#1/#2）：对活跃用户已配、启用中的 provider 逐个真实探活。

    - 发现异常节点（认证失效/欠费即禁、限流/超时累计达阈值）→ provider_gate 自动屏蔽并标记；
    - 发现已屏蔽节点已恢复 → 顺序流量测试全过后自动解禁（取消标记）；
    - 任一节点禁用态翻转 → 记日志 + oplog。调度为**动态选型**（rank_providers 调用时读熔断态），
      故节点状态一变，下一次决策自动重新分配（req#2），无需持久化角色→模型表重算。

    含周末（everyday）：Key 有效性与市场是否开盘无关。探活为近零成本单发，**不设预算门**——
    要能查出「已超预算」用户的死 Key（否则其失效节点永远发现不了）。category=model_capability
    → 遵守全局总开关 + 用户自动更新主开关 + 最低运行需求门控（_iter_users）。"""
    if not _wl_store or not _auth_store:
        return
    from bottleneck_hunter.llm_clients.factory import is_provider_active

    changed_total = 0
    for uid, _store, _budget in _iter_users("model_capability"):
        try:
            keyed = [k["provider"] for k in _auth_store.get_user_api_keys(uid)]
        except Exception:  # noqa: BLE001
            continue
        changed: list[str] = []
        for prov in keyed:
            if not is_provider_active(prov):
                continue   # 管理员禁用的 provider 不巡检
            try:
                if await _probe_and_update_provider(uid, prov):
                    changed.append(prov)
            except Exception as e:  # noqa: BLE001  单节点异常不阻断其余节点/用户
                logger.warning("LLM 节点巡检异常 %s/%s: %s", uid[:8] if uid else "-", prov, e)
        if changed:
            changed_total += len(changed)
            names = "、".join(changed)
            logger.info("LLM 节点状态变更(user=%s): %s → 已触发动态重新分配",
                        uid[:8] if uid else "global", names)
            _oplog(uid, "LLM节点智能巡检", detail=f"节点状态变更并自动重新分配：{names}", result="success")
    logger.info("LLM 节点每日巡检完成：本轮 %d 个节点状态翻转", changed_total)


async def job_stale_refresh() -> None:
    """陈旧兜底刷新：刷新每个用户超过其阈值(默认24h)未更新的观察池标的。

    安全网——覆盖"当天定时任务没跑成/新加入/临时停用后恢复"的标的。
    价格已由全局价格 job 保鲜(落共享层)，此处重点是逐只刷情报与策略(**每用户 LLM，花预算**)，
    故归 daily_decision 每用户门控（用户关了自动决策即不再自动烧其预算）。
    """
    from bottleneck_hunter.watchlist.price_pipeline import fetch_price_batch
    from bottleneck_hunter.watchlist.strategy_engine import refresh_intelligence_one, refresh_strategy_one
    for uid, store, budget in _iter_users("daily_decision"):
        try:
            label = f"user={uid[:8]}" if uid else "global"
            threshold = int(store.get_auto_update_config().get("stale_threshold_hours", "24") or 24)
            stale = store.get_stale_tickers(max_age_hours=threshold)
            if not stale:
                continue
            # P2: 每 tick 限量，把大批积压摊到全天多个 interval tick，避免停机/日更漏跑后
            # 几十上百票在一个 tick 齐发撞 Yahoo。处理过的变新鲜，下个 tick 自动轮到剩下的。
            # 旋钮 STALE_REFRESH_MAX_PER_TICK（默认 25，interval 6h → 100 票约 1 天匀速排空）。
            import os as _os
            _cap = int(_os.environ.get("STALE_REFRESH_MAX_PER_TICK", "25") or 25)
            if len(stale) > _cap:
                logger.info("Stale refresh (%s): %d 个积压，本 tick 限处理 %d，余下顺延", label, len(stale), _cap)
                stale = stale[:_cap]
            logger.info("Stale refresh (%s): %d 个标的超过 %dh 未更新", label, len(stale), threshold)
            # 按市场分组刷价
            by_market: dict[str, list[str]] = {}
            for s in stale:
                by_market.setdefault(s.get("market") or "us_stock", []).append(s["ticker"])
            for market, tickers in by_market.items():
                try:
                    await fetch_price_batch(tickers, store, market=market)
                except Exception as e:
                    logger.warning("Stale 刷价失败 (%s/%s): %s", label, market, e)
            # 逐只刷情报 + 策略（预算不足时静默跳过）
            if store.is_low_ai_traffic():
                # 省流模式：刷价已完成（上面），情报/策略是这笔任务里最贵的两次 LLM 调用
                # （实测一周 263 次 strategy_generation ≈ 该任务独占的最大头）。低频下暂缓，
                # 决策链本身会在需要时按需刷新，不依赖这里的兜底。
                logger.info("Stale refresh (%s): 省流模式，跳过 %d 只的情报/策略刷新", label, len(stale))
                continue
            for s in stale:
                if budget and not budget.can_spend():
                    logger.info("Stale refresh (%s) 预算不足，停止情报/策略刷新", label)
                    break
                entry = store.get_by_ticker(s["ticker"])
                if not entry:
                    continue
                try:
                    await _drain_sse(refresh_intelligence_one(s["ticker"], entry["id"], store, budget))
                    await _drain_sse(refresh_strategy_one(s["ticker"], entry["id"], store, budget))
                except Exception as e:
                    logger.warning("Stale 情报/策略刷新失败 %s: %s", s["ticker"], e)
            store.update_pipeline_status(
                "stale_refresh",
                last_run_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                last_status="success", stocks_processed=len(stale), stocks_total=len(stale),
            )
        except Exception as e:
            logger.error("Stale refresh (user=%s) failed: %s", uid[:8] if uid else "global", e)


async def job_full_refresh(market: str = "us_stock") -> None:
    """周期性全量刷新：数据管道 → 宏观 → 完整决策 → 复盘，一条龙。

    对应"周期性自动全量更新，刷新所有数据和决策环节"。category=full_refresh。
    复用现有各 job 函数，串行执行保证顺序（先数据后决策）。
    """
    if not _get_active_user_stores("full_refresh"):
        return  # 无启用用户 / 全局关闭
    logger.info("Full refresh (%s) 开始：数据→宏观→决策→复盘", market)
    try:
        await job_price_update(market)
        await job_daily_scan(market)
        # 宏观刷新两市一致（job_macro_update 内部按有持仓的市场取数；不再仅美股触发）
        await job_macro_update()
        await job_catalyst_scan()
        # 完整决策（L1→L4+投委会）
        from bottleneck_hunter.watchlist.decision_engine import run_daily_decision
        for uid, store, budget in _iter_users("full_refresh"):
            try:
                await _drain_sse(run_daily_decision(store, budget, scope="full", market=market))
            except Exception as e:
                logger.error("Full refresh 决策 (user=%s) failed: %s", uid[:8] if uid else "global", e)
        await job_auto_review(market)
        logger.info("Full refresh (%s) 完成", market)
    except Exception as e:
        logger.error("Full refresh (%s) failed: %s", market, e)


# ---------------------------------------------------------------------------
# 任务规格表（单一真值源）：id, func, kwargs, timezone, kind, name
# init_scheduler 与 reschedule_all_from_config 都据此从时间表配置构建触发器。
# 定义在文件末尾——此时所有 job 函数已定义。
# kind: "daily"(mon-fri) | "weekly"(day_of_week 来自配置) | "interval"(interval_hours)
# ---------------------------------------------------------------------------
async def job_oplog_prune() -> None:
    """操作日志保留清理：删除超过 30 天的记录。"""
    try:
        n = _wl_store.prune_operations(30) if _wl_store else 0
        if n:
            logger.info("操作日志清理：删除 %d 条(>30天)", n)
    except Exception as e:  # noqa: BLE001
        logger.warning("操作日志清理失败: %s", e)


async def job_poll_resting_orders() -> None:
    """挂单（限价单）轮询：到期自动取消 + 开市时段按限价尝试成交。每小时。

    随「自动决策」门控（daily_decision）。成交不烧 LLM 预算，仅刷价+撮合，代价有界。
    """
    from bottleneck_hunter.watchlist.market_hours import is_market_open
    from bottleneck_hunter.watchlist.price_pipeline import fetch_price_batch
    from bottleneck_hunter.watchlist.trade_executor import execute_trade
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for uid, store, budget in _iter_users("daily_decision"):
        try:
            # 0. 开市补执行 pending（2026-11）。决策任务固定在 18:30 / 19:30 北京跑，两市那时都已闭市，
            #    「闭市不成交」守卫会把全部待确认计划保留下来——而**没有任何任务在开市后把它们推出去**。
            #    实测 11-17~11-24 七个交易日零成交，仓位卡在 13%（L2 目标 21%），待确认单一直烂到 14 天收尸。
            #    这里复用本任务已有的「每小时 + 开市判断」骨架，把积压的 pending 在开市时段消化掉。
            from bottleneck_hunter.watchlist.auto_execute import (
                auto_execute_pending,
                is_auto_execute_enabled,
            )

            for _mkt in ("a_stock", "us_stock"):
                if not is_market_open(_mkt):
                    continue
                _mstore = store.for_market(_mkt)
                if not is_auto_execute_enabled(_mstore):
                    continue
                if not _mstore.get_pending_executions():
                    continue
                try:
                    async for _evt in auto_execute_pending(_mstore, _mkt):
                        pass  # 事件仅供 UI；此处只需把积压推完
                except Exception as e:  # noqa: BLE001 —— 补执行失败不得影响挂单撮合
                    logger.warning("开市补执行 pending 失败 (%s/%s): %s", uid[:8] if uid else "g", _mkt, e)

            resting = store.get_resting_executions()
            if not resting:
                continue
            # 1. 到期取消（不看开市，任何时候都该过期）
            live: list[dict] = []
            for r in resting:
                ru = r.get("resting_until") or ""
                if ru and ru <= now_iso:
                    store.expire_execution(r["id"], "[挂单到期自动取消]")
                else:
                    live.append(r)
            # 2. 按市场分组，仅对开市市场刷价 + 撮合
            by_market: dict[str, list[dict]] = {}
            for r in live:
                by_market.setdefault(r.get("market") or "us_stock", []).append(r)
            for market, orders in by_market.items():
                if not is_market_open(market):
                    continue
                mstore = store.for_market(market)
                tickers = sorted({o["ticker"] for o in orders if o.get("ticker")})
                try:
                    await fetch_price_batch(tickers, mstore, market=market)  # 走 yf_gate 限速刷新
                except Exception as e:
                    logger.warning("挂单轮询刷价失败 (%s): %s", market, e)
                filled = 0
                for o in orders:
                    try:
                        res = execute_trade(mstore, o["id"])
                        if res and "error" not in res and not res.get("rested"):
                            filled += 1
                    except Exception as e:
                        logger.warning("挂单成交尝试失败 %s: %s", o.get("ticker"), e)
                if filled:
                    logger.info("挂单轮询 (user=%s/%s): 成交 %d/%d",
                                uid[:8] if uid else "global", market, filled, len(orders))
        except Exception as e:
            logger.error("挂单轮询 (user=%s) failed: %s", uid[:8] if uid else "global", e)


# P0-B（N-2）：待确认计划的收尸期。与挂单上限（14 天）对齐——挂单到期会被
# job_poll_resting_orders 撤掉，而非挂单的 pending 此前**没有任何到期机制**，
# 失败回滚又会把它滚回 pending，于是同一笔单可以永远躺着、每天重试、无人知晓。
_STALE_PENDING_DAYS = 14


async def job_expire_stale_pending() -> None:
    """长期滞留的待确认执行计划 → expired，并留痕（区别于「刚生成还没轮到」）。

    只看 pending 且非挂单：挂单有自己的到期轮询（job_poll_resting_orders）。
    留痕带 attempt_count，让「失败 30 次的僵尸单」在日志里一眼可辨。
    """
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(days=_STALE_PENDING_DAYS)).isoformat(timespec="seconds")
    # 2026-11：收尸**不需要 LLM**，因此不能走 `_iter_users("daily_decision")`——那个入口会按
    # `_user_eligible_for_automation` 过滤掉「没配可用 LLM / 长期未登录」的用户，而恰恰是这些
    # 用户的旧单最容易烂在库里（实测 11 笔 7~9 月的 pending 全部属于被冻结的用户，清理任务
    # 每天报 success、processed=0，因为遍历到的用户列表里根本没有它们）。
    # 这里直接按库里实际存在 pending 的用户集合收尸，与用户的自动化开关无关。
    if not _wl_store:
        return
    _owners: set[str] = set()
    try:
        conn = _wl_store._connect()
        try:
            rows = conn.execute(
                "SELECT DISTINCT user_id FROM execution_plans WHERE status = 'pending'"
            ).fetchall()
            _owners = {r[0] for r in rows if r[0]}
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 —— 取不到用户集合就退回原路径
        logger.debug("收尸任务读取待清理用户失败: %s", e)
    _targets = [("", _wl_store)] if not _owners else [(u, _wl_store.for_user(u)) for u in sorted(_owners)]
    for uid, store in _targets:
        _budget = None
        try:
            stale = store.get_stale_pending_executions(cutoff)
            if not stale:
                continue
            for p in stale:
                reason = (f"[滞留 {_STALE_PENDING_DAYS} 天自动过期] 累计尝试 "
                          f"{int(p.get('attempt_count') or 0)} 次"
                          + (f"；最后错误：{p.get('last_error')}" if p.get("last_error") else ""))
                if not store.expire_stale_pending(p["id"], reason[:300]):
                    continue
                try:
                    from bottleneck_hunter.web.oplog import record_operation

                    record_operation(
                        uid, "待确认计划滞留过期",
                        category="error",  # 进推送白名单：定期收尸要能被人看见，否则等于没收
                        detail=(f"{p.get('market') or ''} {p.get('ticker') or ''} 的 {p.get('action') or ''} "
                                f"计划滞留超过 {_STALE_PENDING_DAYS} 天未成交，已自动过期。"
                                f"累计尝试 {int(p.get('attempt_count') or 0)} 次。"
                                + (f"最后错误：{p.get('last_error')}" if p.get("last_error") else ""))[:300],
                        result="partial", market=p.get("market") or "",
                        meta={"plan_id": p["id"], "attempt_count": int(p.get("attempt_count") or 0),
                              "last_error": p.get("last_error") or ""},
                    )
                except Exception as e:  # noqa: BLE001 —— 留痕失败不得影响收尸
                    logger.debug("滞留过期留痕失败 %s: %s", p.get("id"), e)
            logger.info("待确认计划收尸 (user=%s): 过期 %d 条",
                        uid[:8] if uid else "global", len(stale))
        except Exception as e:
            logger.error("待确认计划收尸 (user=%s) failed: %s", uid[:8] if uid else "global", e)


async def job_poll_imap() -> None:
    """系统级：拉取转发到系统收件箱的银行邮件，解读附件/正文并入库（管理员专用）。"""
    if not _wl_store:
        return
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not is_global_enabled(_auth_store):
        logger.info("自动更新全局总开关关闭，跳过邮件轮询")
        return
    import asyncio as _asyncio

    from bottleneck_hunter.auth.email_sender import imap_configured, resolve_imap_config
    cfg = resolve_imap_config(_auth_store)
    if not imap_configured(cfg):
        return  # 运行时闸：未配 IMAP 则空转不报错
    if not cfg.get("poll_enabled", True):
        return  # 管理员关闭了自动轮询开关（手动「立即轮询」不受此限）
    from bottleneck_hunter.vip.mail_ingest import poll_inbox
    try:
        counts = await _asyncio.to_thread(poll_inbox, _wl_store, _auth_store)  # imaplib 阻塞→to_thread
    except Exception as e:
        # ponytail: 认证/账户类硬错（密码错/IMAP 未开通/账户异常）重试永不自愈——静音 return，
        # 视同「未正确配置」，不污染心跳、不触发守卫每日反复补跑刷屏。瞬态错（网络/超时）仍抛出让守卫补跑。
        # 天花板：靠关键词判定，非 IMAP 响应码精析；新硬错措辞需补进 _persist 列表。
        msg = str(e).lower()
        _persist = ("login", "auth", "authenticate", "credential", "password",
                    "abnormal", "not open", "not enabled", "disabled", "535", "invalid")
        if any(k in msg for k in _persist):
            logger.warning("邮件轮询：IMAP 认证/账户异常，视为未正确配置，静音跳过（不触发守卫补跑）：%s", e)
            return
        raise
    if counts.get("processed") or counts.get("rejected") or counts.get("errors"):
        logger.info("邮件轮询: %s", counts)


# ---------------------------------------------------------------------------
# System watchdog：每日巡检所有周期任务是否静默失败 + 主动补跑 + 报告
# ---------------------------------------------------------------------------

# 各 kind 判「明显超期」的阈值（小时）。刻意宽松：只抓多天真空（用户要的是「明显的错误时间间隔」），
# 不做交易日历精算——阈值已清掉周末/正常周期的自然间隔，零误报。
# ponytail: 纯阈值判定；升级路径＝按真实交易日历精算 expected_run 以抓 1 天级漏跑。
_OVERDUE_HOURS = {
    "daily":    84,        # mon-fri：清掉周五→周一自然 ~3 天间隔（84>72），只抓 ≥~4 天真空
    "everyday": 48,        # 含周末，2 天没跑即超期
    "weekly":   9 * 24,    # 名义 7 天 + 2 天宽限（漏一个周六 → 次周一二即抓）
    "monthly":  40 * 24,   # 名义 30 天 + 宽限
}
# 心跳状态异常（除超期外也应补跑）：上次执行报错，或被启动复位为 interrupted（崩溃中断）。
_UNHEALTHY_STATUSES = {"error", "interrupted"}


def _overdue_threshold_hours(kind: str, interval_hours) -> float:
    if kind == "interval":
        return max(3.0, 3.0 * float(interval_hours or 6))   # 轮询：3×周期没跑＝调度器可能死了
    return float(_OVERDUE_HOURS.get(kind, 48))


def _is_overdue(kind: str, last_run_at, interval_hours=6, now=None) -> bool:
    """据心跳 last_run_at 判某 job 是否明显超期。无心跳/不可解析＝从未跑过＝超期。"""
    now = now or datetime.now(timezone.utc)
    if not last_run_at:
        return True
    try:
        dt = datetime.fromisoformat(str(last_run_at))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return True
    age_h = (now - dt).total_seconds() / 3600
    return age_h > _overdue_threshold_hours(kind, interval_hours)


def _scan_overdue(schedule: dict, hb: dict, now=None) -> list[str]:
    """纯函数：据心跳表挑出超期/状态异常的 job_id（不含 system_watchdog 自身）。守卫与测试共用。"""
    now = now or datetime.now(timezone.utc)
    out = []
    for spec in _JOB_SPECS:
        job_id, _f, _kw, _tz, kind, _n = spec
        if job_id == "system_watchdog":
            continue
        row = hb.get(f"job:{job_id}") or {}
        interval_h = (schedule.get(job_id, {}) or {}).get("interval_hours", 6)
        if _is_overdue(kind, row.get("last_run_at"), interval_h, now) \
                or str(row.get("last_status", "")) in _UNHEALTHY_STATUSES:
            out.append(job_id)
    return out


async def _run_job_now(job_id: str) -> None:
    """按 job_id 立即补跑一次（复用心跳 wrapper，再盖一次章）。补跑只对超期 job 发起，
    与正在跑的排期天然不叠（超期＝近期没跑）。ponytail: 无硬互斥锁，靠「超期才补」规避并发。"""
    spec = next((s for s in _JOB_SPECS if s[0] == job_id), None)
    if not spec:
        return
    func, kw = spec[1], spec[2] or {}
    await _wrap_job_heartbeat(job_id, func)(**(kw or {}))


async def _probe_business_staleness() -> list[str]:
    """治本探针：抓「心跳成功但产出陈旧」——周更漏跑致 L2 卡住这类假成功心跳看不到的空转。

    逐 weekly_strategy 门控用户，检查每市场 L2 组合策略是否超 _STALE_UPSTREAM_DAYS 天。
    陈旧则强制重生 L1→L2，并（若该用户开了日常决策）当日补跑 L1→L4，使执行操作同日恢复，
    不再静默卡到下一个周六。预算/分类开关均尊重。
    """
    from bottleneck_hunter.watchlist.decision_engine import (
        _STALE_UPSTREAM_DAYS,
        _upstream_age_days,
        run_daily_decision,
        run_macro_strategy,
        run_strategic_plan,
    )
    findings: list[str] = []
    for uid, store, budget in _iter_users("weekly_strategy"):
        for market in ("us_stock", "a_stock"):
            try:
                s = store.for_market(market)
                strat = s.get_latest_strategic_plan()
                if not strat:
                    continue   # 该市场从未生成过 L2：非陈旧（交给 weekly 补跑），跳过
                l2_age = _upstream_age_days(strat.get("created_at", ""))
                if l2_age is not None and l2_age <= _STALE_UPSTREAM_DAYS:
                    continue   # L2 够新
                if not budget.can_spend():
                    findings.append(f"{market}/{uid[:8] or 'global'} L2陈旧但预算不足未重生")
                    continue
                age_txt = "?" if l2_age is None else f"{l2_age:.0f}d"
                findings.append(f"{market}/{uid[:8] or 'global'} L2陈旧({age_txt})→重生并补决策")
                f1 = await _drain_sse(run_macro_strategy(s, budget, market=market))
                f2 = await _drain_sse(run_strategic_plan(s, budget, market=market, force=True))
                fatal = f1 or f2
                if not fatal and store.is_auto_update_enabled("daily_decision"):
                    fatal = await _drain_sse(run_daily_decision(s, budget, scope="full", market=market))
                if fatal:
                    # 解套也撞上无可用 LLM：如实记录，不谎报已解套（绝境兜底已尽力仍不可达＝用户 key 全失效）。
                    findings.append(f"{market}/{uid[:8] or 'global'} 解套失败:决策链无可用 LLM(请检查AI配置)")
            except Exception as e:  # noqa: BLE001
                logger.error("守卫业务探针 %s/%s 失败: %s", market, uid[:8] if uid else "global", e)
                findings.append(f"{market}/{uid[:8] or 'global'} 解套失败:{str(e)[:60]}")
    return findings


_VIP_PROJ_STALE_DAYS = 4   # VIP 推算日历天数落后阈值：吸收周末 + A股傍晚跑的1天偏移，>4天=真卡住


def _vip_proj_age_days(as_of_date: str, now=None) -> int | None:
    """VIP 推算 as_of_date（北京日期口径）距北京今天的日历天数；无法解析返回 None。"""
    from datetime import date
    try:
        y, m, d = (int(x) for x in str(as_of_date).split("-"))
        proj = date(y, m, d)
    except (ValueError, TypeError):
        return None
    today = (now or datetime.now(_TZ_CN)).date()
    return (today - proj).days


async def _probe_vip_projection_staleness(now=None) -> list[str]:
    """治本探针（VIP）：抓「job_vip_project 心跳成功但推算未推进」的假成功。

    逐 vip_project 门控用户×市场×可见账户读 latest_projection_date，超 _VIP_PROJ_STALE_DAYS 天
    即判卡住（如逐日重估全被缺价/非美元静默跳过、成本回写没跑等）。检测阶段只读，命中的市场在
    检测完成后统一 _run_job_now 补跑一次（含补价，与定时同逻辑），使推算当日推进，不再静默停摆。
    从未推算过的账户（无美元持仓/空账户，latest 为空）非陈旧，跳过。
    """
    findings: list[str] = []
    stale_markets: set[str] = set()
    for uid, store, _budget in _iter_users("vip_project"):
        for market in ("us_stock", "a_stock"):
            try:
                wl = store.for_market(market)
                for acct in wl.list_vip_accounts(include_hidden_default=False):
                    ref = (acct.get("account_ref") or "").strip()
                    if not ref:
                        continue
                    d = wl.latest_projection_date(ref)
                    if not d:
                        continue   # 从未推算：非陈旧，跳过
                    age = _vip_proj_age_days(d, now)
                    if age is not None and age > _VIP_PROJ_STALE_DAYS:
                        stale_markets.add(market)
                        findings.append(f"{market}/{uid[:8] or 'global'}/{ref} 推算停在{d}({age}d)")
            except Exception as e:  # noqa: BLE001
                logger.error("守卫VIP推算探针 %s/%s 失败: %s", market, uid[:8] if uid else "global", e)
    for market in sorted(stale_markets):
        job_id = "us_vip_project" if market == "us_stock" else "cn_vip_project"
        try:
            await _run_job_now(job_id)
        except Exception as e:  # noqa: BLE001
            logger.error("守卫VIP推算补跑 %s 失败: %s", job_id, e)
            findings.append(f"{market} VIP推算补跑失败:{str(e)[:60]}")
    return findings


def _build_watchdog_report(overdue, caught_up, still_failed, stale_biz, stale_vip=None) -> str:
    """把巡检结果拼成一行白话总结（进操作日志 + IM 推送）。"""
    parts = []
    if overdue:
        tail = "…" if len(overdue) > 6 else ""
        parts.append(f"发现 {len(overdue)} 项周期任务超期/异常（{', '.join(overdue[:6])}{tail}）")
    if caught_up:
        parts.append(f"已自动补跑 {len(caught_up)} 项")
    if still_failed:
        parts.append(f"{len(still_failed)} 项补跑仍失败（{'; '.join(still_failed[:3])}）")
    if stale_biz:
        parts.append(f"修复 {len(stale_biz)} 项组合策略陈旧（{', '.join(stale_biz[:4])}）")
    if stale_vip:
        parts.append(f"修复 {len(stale_vip)} 项VIP推算陈旧（{', '.join(stale_vip[:4])}）")
    return "；".join(parts) or "巡检正常"


async def job_system_watchdog() -> None:
    """系统级每日守卫：巡检所有周期任务心跳，超期/失败者主动补跑，产出陈旧则强制解套，记报告。

    抓两类静默失败：
    ① 调度器漏跑（心跳超期/interrupted）——服务停机/misfire → 补跑对应 job。
    ② 心跳成功但产出陈旧（假成功）——如周更漏跑致 L2 卡住 → 逐用户强制重生 L1/L2 + 当日补决策；
       或 VIP 每日推算静默停摆（缺价/非美元全跳过、成本未回写）→ 补跑 job_vip_project。
    """
    if not _wl_store:
        return
    from bottleneck_hunter.watchlist.schedule_config import get_global_schedule, is_global_enabled
    if not is_global_enabled(_auth_store):
        logger.info("全局总开关关闭，跳过系统守卫巡检")
        return

    schedule = get_global_schedule(_auth_store)
    hb = {r["pipeline_name"]: r for r in _wl_store.get_pipeline_statuses()
          if str(r.get("pipeline_name", "")).startswith("job:")}

    overdue = _scan_overdue(schedule, hb)
    caught_up, still_failed = [], []
    for job_id in overdue:
        try:
            await _run_job_now(job_id)
            caught_up.append(job_id)
        except Exception as e:  # noqa: BLE001
            logger.error("守卫补跑 %s 失败: %s", job_id, e)
            still_failed.append(f"{job_id}:{str(e)[:80]}")

    stale_biz = await _probe_business_staleness()
    stale_vip = await _probe_vip_projection_staleness()

    if not overdue and not stale_biz and not stale_vip:
        logger.info("系统守卫巡检：全部周期任务心跳正常")
        return

    summary = _build_watchdog_report(overdue, caught_up, still_failed, stale_biz, stale_vip)
    logger.warning("系统守卫巡检: %s", summary)
    # 报告进每个活跃用户的操作日志（rare：仅有问题时才写）+ 经 _maybe_push 推给配了 webhook 的用户。
    for uid, _s, _b in _get_active_user_stores(None):
        if still_failed:
            _oplog(uid, "系统守卫巡检", error=summary)
        else:
            _oplog(uid, "系统守卫巡检", detail=summary, result="success")


async def job_forum_ai_round() -> None:
    """论坛 AI 自主发言（opt-in，低频）：每板 gating 于 forum_settings.ai_enabled，每轮 ≤3 帖。

    ponytail: 只受管理员全局总开关 + 每板自身 ai_enabled 两道门，不挂 auto_update 分类
    （§十三「不引入配置系统」）。故用 _iter_users()（category=None）遍历，不走 eligibility/category 门。
    """
    from bottleneck_hunter.watchlist.schedule_config import is_global_enabled
    if not is_global_enabled(_auth_store):
        return
    for uid, store, _budget in _iter_users():
        if not uid:
            continue  # 论坛按真实用户板隔离，无全局板（单用户模式无 sub→跳过）
        try:
            bound = store.for_user(uid)
            if bound.is_low_ai_traffic():
                # 省流模式：论坛 AI 发帖是纯娱乐性 token 消耗，无决策价值，整轮跳过。
                logger.info("Forum AI round (user=%s) 跳过：已开启省流模式", uid[:8])
                continue
            if not bound.is_forum_ai_enabled():
                continue
            from bottleneck_hunter.watchlist.forum_ai import run_forum_ai_round
            r = await run_forum_ai_round(bound, uid, max_posts=3, distill=True)  # 仅调度轮蒸馏立场备忘(#6)
            if r["posts"] or r["replies"]:
                _oplog(uid, "论坛AI发言", detail=f"本轮发帖 {r['posts']} 篇、回帖 {r['replies']} 条")
        except Exception as e:
            logger.error("Forum AI round (user=%s) failed: %s", uid[:8], e)
            _oplog(uid, "论坛AI发言", error=str(e))


_JOB_SPECS = [
    ("us_price_premarket",     job_price_update,        {"market": "us_stock"}, _TZ_CN        , "daily",    "US pre-market price update"),
    ("us_price_postmarket",    job_price_update,        {"market": "us_stock"}, _TZ_CN        , "daily",    "US post-market price update"),
    ("us_vip_project",         job_vip_project,         {"market": "us_stock"}, _TZ_CN        , "daily",    "US VIP daily MTM projection"),
    ("us_daily_scan",          job_daily_scan,          {"market": "us_stock"}, _TZ_CN        , "daily",    "US daily news/SEC/options scan"),
    ("cn_price_premarket",     job_price_update,        {"market": "a_stock"},  _TZ_CN,         "daily",    "A-stock pre-market price update"),
    ("cn_price_postmarket",    job_price_update,        {"market": "a_stock"},  _TZ_CN,         "daily",    "A-stock post-market price update"),
    ("cn_vip_project",         job_vip_project,         {"market": "a_stock"},  _TZ_CN,         "daily",    "A-stock VIP daily MTM projection"),
    ("cn_daily_scan",          job_daily_scan,          {"market": "a_stock"},  _TZ_CN,         "daily",    "A-stock daily news scan"),
    ("macro_update",           job_macro_update,        {},                     _TZ_CN        , "daily",    "Macro data update (VIX/Treasury/DXY)"),
    ("us_daily_decision",      job_daily_decision,      {"market": "us_stock"}, _TZ_CN        , "daily",    "Daily decision (L1-L4+committee)"),
    ("us_catalyst_scan",       job_catalyst_scan,       {},                     _TZ_CN        , "daily",    "Catalyst scan & expiry check"),
    ("us_weekly_strategy",     job_weekly_strategy,     {"market": "us_stock"}, _TZ_CN        , "weekly",   "Weekly macro strategy (L1+L2)"),
    ("us_auto_review",         job_auto_review,         {"market": "us_stock"}, _TZ_CN        , "daily",    "Auto review unreviewed sells"),
    ("us_vip_advice_review",   job_vip_advice_review,   {"market": "us_stock"}, _TZ_CN        , "weekly",   "Weekly VIP advice review (再评即结)"),
    ("us_vip_strategy_review", job_vip_strategy_review, {"market": "us_stock"}, _TZ_CN        , "monthly",  "Monthly VIP strategy review"),
    ("cn_daily_decision",      job_daily_decision,      {"market": "a_stock"},  _TZ_CN,         "daily",    "A-stock daily decision (L1-L4+committee)"),
    ("cn_catalyst_scan",       job_catalyst_scan,       {},                     _TZ_CN,         "daily",    "A-stock catalyst scan & expiry"),
    ("cn_weekly_strategy",     job_weekly_strategy,     {"market": "a_stock"},  _TZ_CN,         "weekly",   "A-stock weekly macro strategy (L1+L2)"),
    ("cn_auto_review",         job_auto_review,         {"market": "a_stock"},  _TZ_CN,         "daily",    "A-stock auto review unreviewed sells"),
    ("cn_vip_advice_review",   job_vip_advice_review,   {"market": "a_stock"},  _TZ_CN,         "weekly",   "A-stock weekly VIP advice review (再评即结)"),
    ("cn_vip_strategy_review", job_vip_strategy_review, {"market": "a_stock"},  _TZ_CN,         "monthly",  "A-stock monthly VIP strategy review"),
    ("decision_run_settle",    job_settle_decision_runs, {},                    _TZ_CN,         "daily",    "Settle T+5 decision-run outcomes"),
    ("us_institutional_update", job_institutional_update, {},                   _TZ_CN        , "weekly",   "Weekly institutional holders & analyst ratings"),
    ("us_earnings_update",     job_earnings_update,     {"market": "us_stock"}, _TZ_CN        , "weekly",   "Weekly earnings update (FMP, incl. consensus)"),
    ("cn_earnings_update",     job_earnings_update,     {"market": "a_stock"},  _TZ_CN,         "weekly",   "A-stock weekly earnings update (Tushare)"),
    ("datasource_report",      job_datasource_report,   {},                     _TZ_CN,         "everyday", "Data source health check & usage report"),
    ("llm_key_health",         job_llm_key_health,      {},                     _TZ_CN,         "everyday", "Daily LLM node key-health inspection (智能巡检)"),
    ("model_calibration",      job_model_calibration,   {},                     _TZ_CN        , "weekly",   "Weekly AI model accuracy calibration"),
    ("model_capability_refresh", job_model_capability_refresh, {},               _TZ_CN        , "weekly",   "Weekly AI model capability re-test (刷新能力分+重新分配)"),
    ("stale_refresh",          job_stale_refresh,       {},                     None,           "interval", "Stale watchlist refresh (safety net)"),
    ("resting_limit_poll",     job_poll_resting_orders, {},                     None,           "interval", "Resting limit-order fill poll"),
    ("mail_ingest_poll",       job_poll_imap,           {},                     None,           "interval", "Forwarded bank-email ingest poll"),
    ("gangtise_catalyst",      job_gangtise_catalyst,   {},                     None,           "interval", "Gangtise calendar/announcement catalyst feed"),
    ("forum_ai_round",         job_forum_ai_round,      {},                     None,           "interval", "Forum AI autonomous posting (opt-in, low-freq)"),
    ("us_full_refresh",        job_full_refresh,        {"market": "us_stock"}, _TZ_CN        , "weekly",   "US full refresh (data+decision)"),
    ("cn_full_refresh",        job_full_refresh,        {"market": "a_stock"},  _TZ_CN,         "weekly",   "A-stock full refresh (data+decision)"),
    ("system_watchdog",        job_system_watchdog,     {},                     _TZ_CN,         "everyday", "System watchdog (silent-failure guard)"),
    ("expire_stale_pending",   job_expire_stale_pending, {},                    None,           "interval", "Expire long-stale pending execution plans"),
]


def _make_trigger(spec, schedule):
    """按 spec 的 kind 和时间表配置构建 APScheduler 触发器。"""
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger
    job_id, _func, _kw, tz, kind, _name = spec
    s = schedule.get(job_id, {}) or {}
    if kind == "interval":
        # 显式传时区：IntervalTrigger 不传时继承宿主机本地时区，UTC 环境下
        # trigger.timezone 会变成 "UTC"，违反「调度统一 Asia/Shanghai」的约定。
        # 对 interval 而言 timezone 不改变节奏（纯 UTC 间隔），但决定 tz 属性口径，
        # 且保证任何宿主时区下行为一致。
        return IntervalTrigger(
            hours=int(s.get("interval_hours", 6) or 6),
            timezone=tz or _TZ_CN,
        )
    hour = int(s.get("hour", 0))
    minute = int(s.get("minute", 0))
    if kind == "monthly":
        # 每月 1 号（能力分保鲜等低频任务）
        return CronTrigger(day=1, hour=hour, minute=minute, timezone=tz)
    if kind == "everyday":
        # 每日含周末（数据源健康巡检：市场不开也要监控连通性）
        return CronTrigger(hour=hour, minute=minute, timezone=tz)
    dow = s.get("day_of_week", "sat") if kind == "weekly" else "mon-fri"
    return CronTrigger(day_of_week=dow, hour=hour, minute=minute, timezone=tz)


def list_job_categories() -> dict[str, str]:
    """job_id → 所属自动更新分类（供前端展示分组）。空串=服务器全局(客观数据，无每用户开关)。"""
    return {
        # 客观免费数据 → 全局(只受管理员总开关)，不作每用户开关
        "us_price_premarket": "", "us_price_postmarket": "",
        "us_daily_scan": "", "cn_price_premarket": "",
        "cn_price_postmarket": "", "cn_daily_scan": "",
        "macro_update": "", "us_institutional_update": "",
        "datasource_report": "",
        # keyed 付费源(各自 Key) → 每用户
        "us_earnings_update": "keyed_data", "cn_earnings_update": "keyed_data",
        # LLM 决策类 → 每用户
        "us_daily_decision": "daily_decision", "cn_daily_decision": "daily_decision",
        "us_catalyst_scan": "catalyst", "cn_catalyst_scan": "catalyst",
        "us_vip_project": "vip_project", "cn_vip_project": "vip_project",
        "us_vip_advice_review": "vip_project", "cn_vip_advice_review": "vip_project",
        "us_vip_strategy_review": "vip_project", "cn_vip_strategy_review": "vip_project",
        "us_weekly_strategy": "weekly_strategy", "cn_weekly_strategy": "weekly_strategy",
        "us_auto_review": "auto_review", "cn_auto_review": "auto_review",
        "decision_run_settle": "auto_review",  # 决策运行台账结算：随自动复盘开关
        "stale_refresh": "daily_decision",  # 情报/策略 LLM 兜底，随自动决策开关
        "resting_limit_poll": "daily_decision",  # 挂单撮合，随自动决策开关
        "mail_ingest_poll": "",  # 系统级银行邮件轮询，仅受管理员全局总开关
        "gangtise_catalyst": "",  # 系统级 Gangtise 催化剂补给，仅受管理员全局总开关
        "forum_ai_round": "",  # 论坛 AI 自主发言：受管理员全局总开关 + 每板 forum_settings.ai_enabled，无 auto_update 分类
        "us_full_refresh": "full_refresh", "cn_full_refresh": "full_refresh",
        "model_calibration": "",
        "model_capability_refresh": "",
        "llm_key_health": "",   # LLM 节点巡检：按用户 Key 探活，无独立每用户开关（随 model_capability 门控）
        "system_watchdog": "",  # 系统级守卫，仅受管理员全局总开关
        "expire_stale_pending": "daily_decision",  # 待确认计划收尸，随自动决策开关
    }


def list_job_labels() -> dict[str, dict]:
    """job_id → 中文说明（前端时间配置逐项显示）。含名称/触发时机/时区/频率。"""
    return {
        # 美股（北京时刻，已按美股时段前后换算；中国无夏令时故固定不漂移）
        "us_price_premarket":  {"label": "美股·盘前行情更新",      "desc": "开盘前采集行情快照",           "tz": "北京", "freq": "工作日"},
        "us_price_postmarket": {"label": "美股·盘后行情更新",      "desc": "收盘后更新行情与技术指标",     "tz": "北京", "freq": "工作日"},
        "us_vip_project":      {"label": "美股·VIP每日推算",       "desc": "按最新收盘价重估持仓市值（待校准）", "tz": "北京", "freq": "工作日"},
        "us_daily_scan":       {"label": "美股·日报扫描",          "desc": "新闻 / SEC 文件 / 期权异动",    "tz": "北京", "freq": "工作日"},
        "macro_update":        {"label": "宏观数据更新",          "desc": "VIX / 美债 / 美元指数 / 北向资金", "tz": "北京", "freq": "工作日"},
        "us_daily_decision":   {"label": "美股·日常决策",          "desc": "L1-L4 分层决策 + 投委会评审",   "tz": "北京", "freq": "工作日"},
        "us_catalyst_scan":    {"label": "美股·催化剂扫描",        "desc": "检测/判定催化剂事件",           "tz": "北京", "freq": "工作日"},
        "us_weekly_strategy":  {"label": "美股·每周策略重生成",    "desc": "L1 宏观 + L2 组合策略全面重算", "tz": "北京", "freq": "每周"},
        "us_auto_review":      {"label": "美股·自动复盘",          "desc": "卖出复盘 + 机会成本 + 偏好学习", "tz": "北京", "freq": "工作日"},
        "us_vip_advice_review": {"label": "美股·VIP建议复盘",      "desc": "按最新行情再评 VIP 建议，结成准确率信号", "tz": "北京", "freq": "每周"},
        "us_vip_strategy_review": {"label": "美股·VIP策略复盘",     "desc": "反思组合策略→修正+经验卡片", "tz": "北京", "freq": "每月1号"},
        "us_institutional_update": {"label": "机构持仓 & 分析师评级", "desc": "美股 13F 机构持仓与评级 + A股十大股东", "tz": "北京", "freq": "每周"},
        "us_earnings_update":  {"label": "美股·财报更新",          "desc": "FMP 财报（含机构一致预期）",   "tz": "北京", "freq": "每周"},
        "cn_earnings_update":  {"label": "A股·财报更新",           "desc": "Tushare 业绩快报/预告",        "tz": "北京", "freq": "每周"},
        "datasource_report":   {"label": "数据源健康巡检",        "desc": "付费源连通探测 + 用量汇总",     "tz": "北京", "freq": "每日"},
        "llm_key_health":      {"label": "LLM 节点智能巡检",      "desc": "探活各节点，异常自动屏蔽/恢复自动解禁并重新分配", "tz": "北京", "freq": "每日"},
        "model_calibration":   {"label": "AI 模型准确率校准",      "desc": "对比历史预测与实际，更新权重", "tz": "北京", "freq": "每周"},
        "model_capability_refresh": {"label": "AI 模型能力分刷新", "desc": "每周重测各模型能力分，据新分重新分配节点", "tz": "北京", "freq": "每周"},
        # A股（北京时区）
        "cn_price_premarket":  {"label": "A股·盘前行情更新",       "desc": "开盘前采集行情快照",           "tz": "北京", "freq": "工作日"},
        "cn_price_postmarket": {"label": "A股·盘后行情更新",       "desc": "收盘后更新行情与技术指标",     "tz": "北京", "freq": "工作日"},
        "cn_vip_project":      {"label": "A股·VIP每日推算",        "desc": "按最新收盘价重估持仓市值（待校准）", "tz": "北京", "freq": "工作日"},
        "cn_daily_scan":       {"label": "A股·日报扫描",           "desc": "新闻 / 公告",                   "tz": "北京", "freq": "工作日"},
        "cn_daily_decision":   {"label": "A股·日常决策",           "desc": "L1-L4 分层决策 + 投委会评审",   "tz": "北京", "freq": "工作日"},
        "cn_catalyst_scan":    {"label": "A股·催化剂扫描",         "desc": "检测/判定催化剂事件",           "tz": "北京", "freq": "工作日"},
        "cn_weekly_strategy":  {"label": "A股·每周策略重生成",     "desc": "L1 宏观 + L2 组合策略全面重算", "tz": "北京", "freq": "每周"},
        "cn_auto_review":      {"label": "A股·自动复盘",           "desc": "卖出复盘 + 机会成本 + 偏好学习", "tz": "北京", "freq": "工作日"},
        "cn_vip_advice_review": {"label": "A股·VIP建议复盘",       "desc": "按最新行情再评 VIP 建议，结成准确率信号", "tz": "北京", "freq": "每周"},
        "cn_vip_strategy_review": {"label": "A股·VIP策略复盘",      "desc": "反思组合策略→修正+经验卡片", "tz": "北京", "freq": "每月1号"},
        # 新增
        "stale_refresh":       {"label": "陈旧兜底刷新",           "desc": "刷新超过阈值未更新的观察池标的", "tz": "轮询", "freq": "每隔N小时"},
        "resting_limit_poll":  {"label": "挂单撮合轮询",           "desc": "开市时段按限价尝试成交，到期自动取消", "tz": "轮询", "freq": "每小时"},
        "mail_ingest_poll":    {"label": "银行邮件自动解读",       "desc": "拉取转发邮件，附件入库+正文进待确认队列", "tz": "轮询", "freq": "每小时"},
        "gangtise_catalyst":   {"label": "Gangtise 催化剂补给",    "desc": "财报日历+公告 → 观察池标的催化剂（幂等）", "tz": "轮询", "freq": "每日"},
        "forum_ai_round":      {"label": "论坛 AI 自主发言",       "desc": "各板 opt-in 开启后，AI 角色低频自主发帖/回帖（每轮≤3）", "tz": "轮询", "freq": "每隔N小时"},
        "decision_run_settle": {"label": "决策运行结算",           "desc": "T+5 回填每轮决策的权益占比变化", "tz": "北京", "freq": "每日"},
        "us_full_refresh":     {"label": "美股·周期性全量刷新",    "desc": "数据+宏观+完整决策+复盘一条龙", "tz": "北京", "freq": "每周"},
        "cn_full_refresh":     {"label": "A股·周期性全量刷新",     "desc": "数据+宏观+完整决策+复盘一条龙", "tz": "北京", "freq": "每周"},
        "system_watchdog":     {"label": "系统守卫巡检",           "desc": "每日巡检周期任务是否静默失败，超期即主动补跑并报告", "tz": "北京", "freq": "每日"},
        "expire_stale_pending": {"label": "滞留计划清收",           "desc": "长期未成交的待确认计划自动过期并留痕（含累计失败次数）", "tz": "轮询", "freq": "每隔N小时"},
    }

