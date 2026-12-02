"""自动更新设置 API — 挂载于 /api/settings

- GET  /auto-update           当前用户的开关/阈值 + 各定时任务状态 + 全局时间表（只读）
- PATCH /auto-update          保存当前用户的开关/阈值
- POST /auto-update/run/{cat} 立即触发某分类的自动更新（后台）
- GET  /schedule              (管理员) 全局时间表 + 全局总开关
- PATCH /schedule             (管理员) 改全局时间表/总开关 → 免重启重排任务
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from bottleneck_hunter.auth.dependencies import get_current_user, require_admin
from bottleneck_hunter.watchlist.store import WatchlistStore
from bottleneck_hunter.watchlist.store_budget import AUTO_UPDATE_DEFAULTS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings"])

_store: WatchlistStore | None = None
_auth_store = None


def set_stores(wl_store: WatchlistStore, auth_store) -> None:
    global _store, _auth_store
    _store = wl_store
    _auth_store = auth_store


def _user_store(user: dict) -> WatchlistStore:
    if _store is None:
        raise HTTPException(status_code=500, detail="Store 未初始化")
    return _store.for_user(user.get("sub", ""))


_DOCS_DIR = Path(__file__).resolve().parents[2] / "docs"
_GUIDE_FILE = _DOCS_DIR / "新用户使用指南V2.3.md"  # 规范文件：GET 读它，admin 上传覆盖它


@router.get("/guide")
async def get_user_guide(user: dict = Depends(get_current_user)):
    """新手必读 · 使用指南：返回规范指南 markdown 原文（前端用 marked 渲染）。

    优先读 V2.3 规范文件；不存在时回退 docs 下最新的「新用户使用指南*.md」。
    """
    if _GUIDE_FILE.exists():
        return {"markdown": _GUIDE_FILE.read_text(encoding="utf-8"), "title": _GUIDE_FILE.stem}
    matches = list(_DOCS_DIR.glob("新用户使用指南*.md"))
    if not matches:
        raise HTTPException(status_code=404, detail="使用指南文件不存在")
    latest = max(matches, key=lambda p: p.stat().st_mtime)
    return {"markdown": latest.read_text(encoding="utf-8"), "title": latest.stem}


class GuideUpload(BaseModel):
    markdown: str = Field(..., min_length=1, max_length=500_000)


@router.post("/guide")
async def upload_user_guide(req: GuideUpload, user: dict = Depends(require_admin)):
    """（管理员）上传 markdown 覆盖新手必读内容，写入规范文件 V2.3。"""
    _DOCS_DIR.mkdir(parents=True, exist_ok=True)
    _GUIDE_FILE.write_text(req.markdown, encoding="utf-8")
    logger.info("新手必读指南已被管理员 %s 更新（%d 字）", user.get("username", "?"), len(req.markdown))
    return {"ok": True, "title": _GUIDE_FILE.stem}


# 分类展示标签
CATEGORY_LABELS = {
    "keyed_data": "付费数据源（财报/期权，用你的 Key）",
    "daily_decision": "日常决策（L1-L4 + 投委会）",
    "weekly_strategy": "每周策略重生成",
    "auto_review": "自动复盘与偏好学习",
    "catalyst": "催化剂扫描",
    "full_refresh": "周期性全量刷新",
}


# ── 用户设置 ────────────────────────────────────────────────
class AutoUpdatePatch(BaseModel):
    master_enabled: bool | None = None
    keyed_data: bool | None = None
    daily_decision: bool | None = None
    weekly_strategy: bool | None = None
    auto_review: bool | None = None
    catalyst: bool | None = None
    full_refresh: bool | None = None
    low_ai_traffic: bool | None = None
    stale_threshold_hours: int | None = Field(None, ge=1, le=720)
    push_webhook_url: str | None = None
    push_channel: str | None = None


@router.get("/auto-update")
async def get_auto_update(user: dict = Depends(get_current_user)):
    from bottleneck_hunter.watchlist.schedule_config import get_global_schedule, is_global_enabled
    from bottleneck_hunter.watchlist.scheduler import get_job_statuses, list_job_categories, list_job_labels

    store = _user_store(user)
    cfg = store.get_auto_update_config()
    cat_map = list_job_categories()
    jobs = get_job_statuses()
    for j in jobs:
        j["category"] = cat_map.get(j["id"], "")
    return {
        "config": cfg,
        "category_labels": CATEGORY_LABELS,
        "jobs": jobs,
        "pipelines": store.get_pipeline_statuses(),
        "global_enabled": is_global_enabled(_auth_store),   # 只读展示
        "global_schedule": get_global_schedule(_auth_store),  # 只读展示（用户看时间但不能改）
        "job_labels": list_job_labels(),                      # 每项时间配置的中文说明
        "is_admin": user.get("role") == "admin",
    }


@router.patch("/auto-update")
async def patch_auto_update(req: AutoUpdatePatch, user: dict = Depends(get_current_user)):
    from bottleneck_hunter.watchlist.push import PUSH_CHANNELS
    store = _user_store(user)
    updates = req.model_dump(exclude_none=True)
    for key, val in updates.items():
        if key == "stale_threshold_hours":
            store.set_auto_update_config(key, str(int(val)))
        elif key == "push_webhook_url":
            u = str(val).strip()
            # ponytail: 仅校验 http(s) scheme 挡掉 file/gopher/data 等滥用；内网/元数据 IP 未拦=残余盲 SSRF
            #（webhook 走非白名单直连，egress_relay 只借道 SEC/新闻白名单、不覆盖此处；完整封禁需 DNS+IP
            # 分类一整套，留升级路径）。空=用户主动清空(允许)。
            store.set_auto_update_config(key, u if (u == "" or u.startswith(("http://", "https://"))) else "")
        elif key == "push_channel":
            v = str(val).strip().lower()
            store.set_auto_update_config(key, v if v in PUSH_CHANNELS else "")
        elif key in AUTO_UPDATE_DEFAULTS:
            store.set_auto_update_config(key, "1" if val else "0")
    return {"status": "ok", "config": store.get_auto_update_config()}


# category → 立即执行时触发的 job 协程工厂。客观数据(价格/新闻/SEC/公告/机构)已归服务器全局、
# 不在每用户"立即刷新"里(观察池一键刷新另有入口)；这里只留每用户可控的类别。
def _run_map(category: str):
    from bottleneck_hunter.watchlist import scheduler as S
    return {
        "keyed_data": [lambda: S.job_earnings_update("us_stock"), lambda: S.job_earnings_update("a_stock"),
                       lambda: S.job_daily_scan("us_stock")],  # daily_scan 内含每用户 options 段
        "daily_decision": [lambda: S.job_daily_decision("us_stock"), lambda: S.job_daily_decision("a_stock"),
                           lambda: S.job_stale_refresh()],
        "weekly_strategy": [lambda: S.job_weekly_strategy("us_stock"), lambda: S.job_weekly_strategy("a_stock")],
        "auto_review": [lambda: S.job_auto_review("us_stock"), lambda: S.job_auto_review("a_stock")],
        "catalyst": [lambda: S.job_catalyst_scan()],
        "full_refresh": [lambda: S.job_full_refresh("us_stock"), lambda: S.job_full_refresh("a_stock")],
    }.get(category)


@router.post("/auto-update/run/{category}")
async def run_now(category: str, user: dict = Depends(get_current_user)):
    """立即触发某分类的自动更新（后台执行，遵守各用户开关）。"""
    factories = _run_map(category)
    if not factories:
        raise HTTPException(status_code=400, detail=f"未知分类: {category}")

    async def _run():
        for f in factories:
            try:
                await f()
            except Exception:
                logger.exception("手动触发 %s 失败", category)

    asyncio.create_task(_run())
    return {"status": "triggered", "category": category}


# ── 管理员：全局时间表 ──────────────────────────────────────
class SchedulePatch(BaseModel):
    global_enabled: bool | None = None
    schedule: dict | None = None   # {job_id: {hour, minute, day_of_week, interval_hours}}


@router.get("/schedule")
async def get_schedule(admin: dict = Depends(require_admin)):
    from bottleneck_hunter.watchlist.schedule_config import get_global_schedule, is_global_enabled
    from bottleneck_hunter.watchlist.scheduler import list_job_categories, list_job_labels
    return {
        "global_enabled": is_global_enabled(_auth_store),
        "schedule": get_global_schedule(_auth_store),
        "categories": list_job_categories(),
        "job_labels": list_job_labels(),
    }


@router.patch("/schedule")
async def patch_schedule(req: SchedulePatch, admin: dict = Depends(require_admin)):
    from bottleneck_hunter.watchlist.schedule_config import set_global_enabled, set_global_schedule
    from bottleneck_hunter.watchlist.scheduler import reschedule_all_from_config
    if req.global_enabled is not None:
        set_global_enabled(_auth_store, req.global_enabled)
    if req.schedule:
        set_global_schedule(_auth_store, req.schedule)
    # 改完立即重排（免重启）
    try:
        reschedule_all_from_config()
    except Exception as e:
        logger.warning("重排任务失败: %s", e)
    from bottleneck_hunter.watchlist.schedule_config import get_global_schedule, is_global_enabled
    return {"status": "ok", "global_enabled": is_global_enabled(_auth_store),
            "schedule": get_global_schedule(_auth_store)}
