"""投资委员会 — 多 LLM 并行评审 + 圆桌讨论 + 共识表决

4 位委员使用不同 LLM 提供商，独立评审 L4 执行计划：
- 风险控制官 (risk)     → deepseek
- 成长投资人 (growth)   → qwen
- 价值投资人 (value)    → kimi
- 逆向投资人 (contrarian) → glm

分歧超阈值时自动触发圆桌讨论，最终汇总共识。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from pathlib import Path

from bottleneck_hunter.chain.json_utils import extract_json_object
from bottleneck_hunter.llm_clients.factory import get_llm_for_position
from bottleneck_hunter.watchlist.budget import BudgetTracker
from bottleneck_hunter.watchlist.evidence import CITE_INSTRUCTION, UNGROUNDED_LABEL, EvidenceIndex
from bottleneck_hunter.watchlist.prompt_guard import sanitize_list
from bottleneck_hunter.watchlist.store import WatchlistStore

logger = logging.getLogger(__name__)

PROMPTS_DIR = Path(__file__).resolve().parents[1] / "chain" / "prompts"

MEMBERS = [
    {
        "role": "risk_officer",
        "label": "🛡 风险控制官",
        "prompt_file": "committee_risk",
        "provider_hint": "deepseek",
        "config_key": "committee_risk",
    },
    {
        "role": "growth_investor",
        "label": "📈 成长投资人",
        "prompt_file": "committee_growth",
        "provider_hint": "qwen",
        "config_key": "committee_growth",
    },
    {
        "role": "value_investor",
        "label": "💎 价值投资人",
        "prompt_file": "committee_value",
        "provider_hint": "kimi",
        "config_key": "committee_value",
    },
    {
        "role": "contrarian",
        "label": "🔄 逆向投资人",
        "prompt_file": "committee_contrarian",
        "provider_hint": "glm",
        "config_key": "committee_contrarian",
    },
]


def _sse(event: str, **data) -> dict:
    return {"event": event, "data": data}


def _load_prompt(name: str) -> str:
    path = PROMPTS_DIR / f"{name}.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    raise FileNotFoundError(f"Prompt 模板不存在: {path}")


# ─────────────────────────────────────────────────────────
# 单成员评审
# ─────────────────────────────────────────────────────────

# 降级备用 provider 优先级（与主模型不同的依次尝试）
_FALLBACK_PROVIDERS = ["deepseek", "qwen", "glm", "kimi"]


def _provider_downgrade_reason(provider: str) -> str:
    """委员 chain 集体落到同一 provider 时，说明各家的指定 provider 为何不可用（供拒因/日志）。"""
    try:
        from bottleneck_hunter.auth.current_user import get_current_user_id
        from bottleneck_hunter.llm_clients import provider_gate

        uid = get_current_user_id()
        parts = []
        for m in MEMBERS:
            hint = (m.get("provider_hint") or "").lower().strip()
            if not hint or hint == provider:
                continue
            info = provider_gate.disabled_info(uid, hint)
            if not info:
                continue  # 只有确实处于禁用态的才写进拒因，正常/未知不凭空指控
            status = (info.get("status") or "").replace("_", " ")
            parts.append(f"{hint}={status or '不可用'}")
        if parts:
            return "指定 provider 不可用（" + "、".join(parts) + "），已降级至 " + provider
    except Exception:  # noqa: BLE001 —— 拒因是诊断信息，取不到不能影响拦截本身
        pass
    return ""


def _build_llm_chain(member: dict) -> list[tuple]:
    """构建该委员的 LLM 调用链：主模型 + 一个不同 provider 的备用模型。

    返回 [(llm, provider, model), ...]，供失败降级依次尝试。
    """
    from bottleneck_hunter.auth.current_user import get_current_user_id
    from bottleneck_hunter.llm_clients.health import health

    chain: list[tuple] = []
    seen: set[str] = set()
    uid = get_current_user_id()

    def _add(hint: str | None = None, position: str | None = None) -> None:
        llm, provider, model = get_llm_for_position(
            position=position, provider_hint=hint, with_fallback=False, max_retries=0
        )
        if llm and provider not in seen:
            chain.append((llm, provider, model))
            seen.add(provider)

    # P1-5：**先按委员指定 provider 取**，让四位委员天然落在四个不同家上。
    # 病史（10-20 起）：角色矩阵里的 qwen/kimi/glm 全部失效后，get_models_for_role 一律回落
    # 到智能调度 top-1（deepseek），四位委员变成同一模型的四次调用 → 独立性守卫把 13 笔
    # 已批准的买入全部拦下（"交叉验证失效"），A股买入再次冻结。指定 provider 只要还有 key
    # 且不在冷却期就直接用它；真正不可用时才退回角色配置/调度，链尾仍有异家备用。
    hint = (member.get("provider_hint") or "").lower().strip()
    if hint and not health.is_open(uid, hint):
        _add(hint=hint)
    # 角色配置 / 智能调度（指定 provider 不可用时的第一顺位）
    if not chain:
        _add(position=member.get("config_key"))
    # 备用：选一个与主模型不同、且**未熔断**的可用 provider（避免把已知失效的 provider 选进链白耗一轮）。
    # 候选池 = 用户全部已注册 provider + 应急链兜底，而非只试硬编码 4 家（否则用户配的其它模型拿不到备用多样性）。
    from bottleneck_hunter.llm_clients.factory import list_custom_provider_ids

    try:
        _universe = list_custom_provider_ids()
    except Exception:
        _universe = []
    _bk_seen: set[str] = set()
    backup_pool = []
    for h in list(_universe) + _FALLBACK_PROVIDERS:
        hl = (h or "").lower().strip()
        if hl and hl not in _bk_seen:
            _bk_seen.add(hl)
            backup_pool.append(hl)
    for hint in backup_pool:
        if hint in seen or health.is_open(uid, hint):
            continue
        fl, fp, fm = get_llm_for_position(provider_hint=hint, with_fallback=False, max_retries=0)
        if fl and fp not in seen:
            chain.append((fl, fp, fm))
            seen.add(fp)
            break
    # 仍为空则退到通用默认
    if not chain:
        dl, dp, dm = get_llm_for_position(with_fallback=False, max_retries=0)
        if dl:
            chain.append((dl, dp, dm))
    return chain


_TRANSIENT_KEYS = (
    "429",
    "overload",
    "rate limit",
    "ratelimit",
    "timeout",
    "timed out",
    "503",
    "502",
    "500",
    "busy",
    "unavailable",
    "temporarily",
)


async def _invoke_with_retry(chain: list[tuple], prompt: str, role: str, max_retry: int = 2) -> tuple[str, str, str]:
    """带重试 + 降级的 LLM 调用。

    主模型(idx=0)对瞬态错误退避重试 max_retry 次；备用模型(idx>0)只试一次即切下一个——
    已经降级到备用还慢/失败，说明该备用同样不可靠，再在它身上重试 2× 只会继续拖时间。
    这正是「不要因单个失败模型过长拖延，及时替换」：单次超时立刻换下一个可用节点。
    返回 (content, provider, model)；全部失败则抛出最后一个异常。
    """
    last_err: Exception | None = None
    from bottleneck_hunter.auth.current_user import get_current_user_id
    from bottleneck_hunter.llm_clients.fallback import classify_reason
    from bottleneck_hunter.llm_clients.health import health

    uid = get_current_user_id()
    for idx, (llm, provider, model) in enumerate(chain):
        attempts = max_retry if idx == 0 else 1  # 备用模型不在同一节点上重试，快速切换
        for attempt in range(attempts):
            try:
                # ponytail: 须 wait_for 硬超时——裸壳同步 invoke 无 asyncio 级超时上限，单个 hang 的模型
                # 会挂死一个 to_thread 线程并拖住整个委员会/决策周期（正是「确保每周期正常执行」要防的）。
                # 超时略高于该模型候选级超时，让 record-only 壳有机会先自然返回；真超时由下方 except 记账。
                from bottleneck_hunter.llm_clients.fallback import cand_timeout

                content = await asyncio.wait_for(
                    asyncio.to_thread(lambda: llm.invoke(prompt).content),  # noqa: B023  立即 await，无延迟绑定后果
                    timeout=cand_timeout(model) + 30,
                )
                health.record_success(uid, provider)  # 恢复：清该 provider 的失败计数
                if idx > 0 or attempt > 0:
                    logger.info("委员 %s 经重试/降级成功（%s/%s, 第%d次）", role, provider, model, attempt + 1)
                if idx > 0:
                    # 真正切到了备用模型 → 提示用户
                    from bottleneck_hunter.llm_clients.fallback import _build_message, push_notice

                    fp, fm = chain[0][1], chain[0][2]
                    reason = classify_reason(last_err) if last_err else "调用异常"
                    push_notice(_build_message(fp, fm, reason, provider, model))
                return content, provider, model
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                transient = any(k in msg for k in _TRANSIENT_KEYS)
                # 记入健康熔断。注：委员链取的裸模型其实已被包成 record-only 记账壳（factory
                # get_llm_for_position with_fallback=False → record_only=True），壳内已记一次。此处
                # 保留手动记账，专为兜住上方 wait_for 超时的场景——超时进本 except 时壳的后台线程
                # 尚未返回、还没记账，删掉这里会让 wait_for 超时漏记熔断。正常失败下双记一次方向
                # 无害（保守偏早熔断，不误伤），权衡后刻意接受轻微 over-accounting 换「超时必记」。
                try:
                    health.record_failure(uid, provider, classify_reason(e))
                except Exception:  # noqa: BLE001
                    pass
                logger.warning(
                    "委员 %s 调用 %s/%s 失败(%s): %s", role, provider, model, "瞬态" if transient else "非瞬态", e
                )
                if not transient:
                    break  # 非瞬态错误：不在同模型重试，直接换备用模型
                if attempt < attempts - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))  # 退避（仅主模型多次尝试时）
    raise last_err or RuntimeError(f"委员 {role} 无可用 LLM")


async def _review_single(
    member: dict,
    execution_plan: dict,
    context: dict,
    ev_idx: EvidenceIndex | None = None,
) -> dict:
    """单个委员独立评审（第 1 轮）"""
    chain = _build_llm_chain(member)
    if not chain:
        return {"role": member["role"], "error": "无可用 LLM", "vote": "abstain"}

    prompt_template = _load_prompt(member["prompt_file"])

    plan_json = json.dumps(execution_plan, ensure_ascii=False)
    macro_summary = context.get("macro_summary", "暂无宏观环境数据")
    account_status = json.dumps(context.get("account_status", {}), ensure_ascii=False)

    format_vars = {
        "execution_plan": plan_json,
        "account_status": account_status,
        "macro_summary": macro_summary,
        "market_context": context.get("market_context", ""),
        "catalyst_data": context.get("catalyst_data", []),
        "sector_trends": context.get("sector_trends", "暂无行业趋势数据"),
        "valuation_data": context.get("valuation_data", {}),
        "peer_comparison": context.get("peer_comparison", "暂无同行业对比数据"),
        "sentiment_data": context.get("sentiment_data", "暂无市场情绪数据"),
        "crowding_data": context.get("crowding_data", "暂无持仓集中度数据"),
        "portfolio_risk": context.get("portfolio_risk", "暂无组合风险数据"),
        "research_evidence": context.get("research_evidence", "暂无券商研报"),
    }

    prompt = prompt_template
    for k, v in format_vars.items():
        # 背景资料可能是 dict/list（build_ticker_background 的真实数据），统一序列化为字符串
        if not isinstance(v, str):
            v = json.dumps(v, ensure_ascii=False, default=str)
        prompt = prompt.replace("{" + k + "}", v)

    # N-29：越线豁免必须让委员看得见。标记本身就在 `execution_plan` 的 JSON 里（整份 result_json
    # 都序列化进 prompt），但它混在十几个键中、没有任何解释——委员不会知道 `mandate_exception`
    # 意味着"这笔已越过 L2 授权"。此处**只做强调**，不改任何 prompt 文件。
    if isinstance(execution_plan, dict) and execution_plan.get("mandate_exception"):
        prompt += (
            "\n\n## ⚠ 越线申报（必须重点审查）\n\n"
            "该计划已被下游标记为 `mandate_exception`：它**超出了 L2 组合策略给这只票的目标权重授权**，"
            "由机会/信念驱动器主动申报越线，成交前需人工确认。"
            f"具体越线幅度见计划中的 `mandate_exception_note`（{execution_plan.get('mandate_exception_note', '')}）。\n"
            "请**就此单独给出判断**：这笔越线是抓住了真实机会，还是仅仅在一个已被证明失效的信念上加码？"
            "若你认为越线缺乏充分依据，应当投反对票——你的否决是这道越线被拦下的最后一道关卡。\n"
        )

    ev_idx = ev_idx or EvidenceIndex()
    if ev_idx:
        prompt += "\n\n" + ev_idx.render() + CITE_INSTRUCTION

    provider, model = "", ""
    try:
        response, provider, model = await _invoke_with_retry(chain, prompt, member["role"])
        result = ev_idx.check(extract_json_object(response))
        result["role"] = member["role"]
        result["provider"] = provider
        result["model"] = model
        return result
    except Exception as e:
        logger.warning("委员 %s 评审失败(已重试+降级): %s", member["role"], e)
        return {"role": member["role"], "error": str(e), "vote": "abstain", "provider": provider, "model": model}


# ─────────────────────────────────────────────────────────
# 第 2 轮：辩论与质疑
# ─────────────────────────────────────────────────────────


def _summarize_round1(reviews: dict[str, dict], exclude_role: str = "") -> str:
    """把第 1 轮各委员评审压缩为简报（供第 2 轮互相质疑）。"""
    role_label = {m["role"]: m["label"] for m in MEMBERS}
    parts = []
    for role, r in reviews.items():
        if role == exclude_role:
            continue
        if r.get("error"):
            continue  # 跳过失败的委员
        concerns = r.get("key_concerns", [])
        concern_str = "；".join(c if isinstance(c, str) else json.dumps(c, ensure_ascii=False) for c in concerns[:3])
        parts.append(
            f"### {role_label.get(role, role)}\n"
            f"- 投票：{r.get('vote', 'abstain')}（信心 {r.get('confidence', 5)}/10）\n"
            f"- 观点：{r.get('overall_assessment', '')}\n"
            f"- 关注点：{concern_str or '无'}"
        )
    return "\n\n".join(parts) if parts else "（其他委员无有效评审）"


async def _review_round2(
    member: dict,
    execution_plan: dict,
    round1_reviews: dict[str, dict],
    ev_idx: EvidenceIndex | None = None,
) -> dict:
    """第 2 轮：委员看到其他人第 1 轮意见后，重新评估并给出终票。"""
    role = member["role"]
    my_r1 = round1_reviews.get(role, {})
    # 若该委员第 1 轮就失败，第 2 轮不再尝试，沿用其失败态
    if my_r1.get("error"):
        return my_r1

    chain = _build_llm_chain(member)
    if not chain:
        return my_r1  # 无可用 LLM，沿用第 1 轮

    template = _load_prompt("committee_rebuttal")
    prompt = (
        template.replace("{member_label}", member["label"])
        .replace("{execution_plan}", json.dumps(execution_plan, ensure_ascii=False))
        .replace(
            "{my_round1}",
            json.dumps(
                {
                    "vote": my_r1.get("vote"),
                    "confidence": my_r1.get("confidence"),
                    "overall_assessment": my_r1.get("overall_assessment", ""),
                    "key_concerns": my_r1.get("key_concerns", []),
                },
                ensure_ascii=False,
            ),
        )
        .replace("{peers_round1}", _summarize_round1(round1_reviews, exclude_role=role))
    )
    ev_idx = ev_idx or EvidenceIndex()
    if ev_idx:
        prompt += "\n\n" + ev_idx.render() + CITE_INSTRUCTION

    try:
        response, provider, model = await _invoke_with_retry(chain, prompt, role)
        result = ev_idx.check(extract_json_object(response))
        result["role"] = role
        result["provider"] = provider
        result["model"] = model
        # 第 2 轮统一字段：rebuttal 作为发言内容
        if result.get("rebuttal") and not result.get("overall_assessment"):
            result["overall_assessment"] = result["rebuttal"]
        return result
    except Exception as e:
        logger.warning("委员 %s 第2轮辩论失败，沿用第1轮: %s", role, e)
        return my_r1  # 第 2 轮失败则保留第 1 轮票


# ─────────────────────────────────────────────────────────
# 圆桌讨论
# ─────────────────────────────────────────────────────────


async def _run_discussion(
    disputed_ticker: str,
    reviews: dict[str, dict],
    execution_plan: dict,
) -> dict:
    """当委员分歧过大时，触发圆桌讨论"""
    llm, provider, model = get_llm_for_position(position="committee_consensus", provider_hint="deepseek")
    if not llm:
        llm, provider, model = get_llm_for_position()
    if not llm:
        return {"error": "无可用 LLM 进行圆桌讨论"}

    prompt_template = _load_prompt("committee_discussion")
    prompt = (
        prompt_template.replace("{disputed_ticker}", disputed_ticker)
        .replace("{risk_officer_review}", json.dumps(reviews.get("risk_officer", {}), ensure_ascii=False))
        .replace("{growth_investor_review}", json.dumps(reviews.get("growth_investor", {}), ensure_ascii=False))
        .replace("{value_investor_review}", json.dumps(reviews.get("value_investor", {}), ensure_ascii=False))
        .replace("{contrarian_review}", json.dumps(reviews.get("contrarian", {}), ensure_ascii=False))
        .replace("{original_plan}", json.dumps(execution_plan, ensure_ascii=False))
    )

    response = await asyncio.to_thread(lambda: llm.invoke(prompt).content)
    return extract_json_object(response)


# ─────────────────────────────────────────────────────────
# 共识汇总
# ─────────────────────────────────────────────────────────


def _member_weights(store, reviews: dict[str, dict], market: str = "") -> dict[str, float]:
    """取每位委员的历史可信权重（model_ratings.calibration_weight，默认 1.0）。

    与 record_prediction 的键一致：(provider, model, role_context=committee_{role})。
    无校准数据时全为 1.0 → 加权表决退化为等权，向后兼容。
    """
    weights: dict[str, float] = {}
    for role, r in reviews.items():
        try:
            w = store.get_calibration_weight(
                r.get("provider", ""), r.get("model", ""), role_context=f"committee_{role}", market=market
            )
            weights[role] = float(w) if w and float(w) > 0 else 1.0
        except Exception:
            weights[role] = 1.0
    return weights


async def _build_consensus(
    reviews: dict[str, dict],
    discussion_results: dict | None = None,
    weights: dict[str, float] | None = None,
) -> dict:
    """汇总评审意见，生成最终共识。

    final_verdict / approval_rate / vote_detail / member_weights 以**加权规则表决**为准
    （确保历史权重真正影响结论），LLM 仅负责叙述性字段（修改建议/风险/总结/少数意见）。
    """
    fallback = _fallback_consensus(reviews, weights)

    llm, provider, model = get_llm_for_position(position="committee_consensus", provider_hint="deepseek")
    if not llm:
        llm, provider, model = get_llm_for_position()
    if not llm:
        return fallback

    role_label = {m["role"]: m["label"] for m in MEMBERS}
    weights = weights or {}
    wlines = [f"- {role_label.get(role, role)}：历史可信权重 {float(weights.get(role, 1.0)):.2f}x" for role in reviews]
    weights_text = "\n".join(wlines) if wlines else "（暂无历史权重，按等权处理）"

    prompt_template = _load_prompt("committee_consensus")
    prompt = (
        prompt_template.replace("{risk_review}", json.dumps(reviews.get("risk_officer", {}), ensure_ascii=False))
        .replace("{growth_review}", json.dumps(reviews.get("growth_investor", {}), ensure_ascii=False))
        .replace("{value_review}", json.dumps(reviews.get("value_investor", {}), ensure_ascii=False))
        .replace("{contrarian_review}", json.dumps(reviews.get("contrarian", {}), ensure_ascii=False))
        .replace(
            "{discussion_results}",
            json.dumps(discussion_results, ensure_ascii=False) if discussion_results else "无圆桌讨论",
        )
        .replace("{member_weights}", weights_text)
    )

    try:
        response = await asyncio.to_thread(lambda: llm.invoke(prompt).content)
        result = extract_json_object(response)
    except Exception as e:
        logger.warning("共识汇总 LLM 失败，使用加权规则引擎: %s", e)
        return fallback

    # verdict/比率/权重以加权规则为准；保留 LLM 的叙述性字段
    result["final_verdict"] = fallback["final_verdict"]
    result["approval_rate"] = fallback["approval_rate"]
    result["vote_detail"] = fallback["vote_detail"]
    result["member_weights"] = fallback["member_weights"]
    result.setdefault("consensus_modifications", [])
    result.setdefault("final_execution_plan", [])
    result.setdefault("key_risks_flagged", [])
    result.setdefault("minority_opinions", [])
    result.setdefault("summary", fallback["summary"])
    return result


# (A) 投委会法定人数：真正表决(approve/reject)的委员数低于此值 → 结论不可背书，强制 needs_review 人工复核。
QUORUM_MIN = 2


def _fallback_consensus(reviews: dict[str, dict], weights: dict[str, float] | None = None) -> dict:
    """规则引擎兜底共识——按委员历史权重做**加权表决**。

    权重缺省全为 1.0 时，与原等权计票结果一致（向后兼容）。
    """
    weights = weights or {}
    votes: dict[str, dict] = {}
    w_approve = w_reject = w_all = 0.0
    n_approve = n_reject = n_ungrounded = 0
    for role, review in reviews.items():
        vote = review.get("vote", "abstain")
        vote = _VOTE_ALIASES.get(vote, vote)  # 归一化 LLM 复数/verdict 风格票值，防有效赞成被误当弃权漏计 quorum
        try:
            w = float(weights.get(role, 1.0))
        except (TypeError, ValueError):
            w = 1.0
        if w <= 0:
            w = 1.0
        votes[role] = {"vote": vote, "confidence": review.get("confidence", 5), "weight": round(w, 2)}
        w_all += w
        # P0-3：赞成票无有效证据引用 → 「无据」，保留展示但不计入通过（按弃权）；反对票不受限（减险不设门槛）
        if review.get("grounded") is False and vote in ("approve", "approve_with_modification"):
            votes[role]["evidence_label"] = UNGROUNDED_LABEL
            n_ungrounded += 1
            continue
        if vote in ("approve", "approve_with_modification"):
            w_approve += w
            n_approve += 1
        elif vote == "reject":
            w_reject += w
            n_reject += 1

    decisive = w_approve + w_reject
    approve_ratio = (w_approve / decisive) if decisive > 0 else 0.0
    reject_ratio = (w_reject / decisive) if decisive > 0 else 0.0

    if decisive == 0:
        verdict = "rejected"
    elif approve_ratio >= 0.75:
        verdict = "approved"
    elif reject_ratio >= 0.75:
        verdict = "rejected"
    elif abs(approve_ratio - reject_ratio) < 1e-9:
        verdict = "needs_discussion"
    elif w_approve > w_reject:
        verdict = "approved_with_modifications"
    else:
        verdict = "rejected"

    # (A) 法定人数闸：真正表决(approve/reject)的委员不足 QUORUM_MIN 时，approved/rejected 皆不可信 → 强制 needs_review。
    # 堵两类误判：「1 人 approve + 余皆故障 → approve_ratio=1.0 → approved」与「全故障 decisive=0 → 假 rejected」。
    valid_n = n_approve + n_reject
    quorum_short = valid_n < QUORUM_MIN
    if quorum_short:
        verdict = "needs_review"

    approval_rate = round(w_approve / w_all * 100) if w_all > 0 else 0
    weighted = any(abs(v["weight"] - 1.0) > 1e-9 for v in votes.values())
    if quorum_short:
        note = f"（⚠️ 有效评审员仅 {valid_n}/{len(reviews)}，多数失败或弃权，结论不可背书，须人工复核）"
    else:
        note = "（加权规则引擎兜底）" if weighted else "（规则引擎兜底）"
    tally = (
        f"加权 赞成 {w_approve:.1f} / 反对 {w_reject:.1f}（{n_approve}赞成/{n_reject}反对）"
        if weighted
        else f"{n_approve} 票赞成, {n_reject} 票反对"
    )
    return {
        "final_verdict": verdict,
        "approval_rate": approval_rate,
        "vote_detail": votes,
        "member_weights": {role: votes[role]["weight"] for role in votes},
        "consensus_modifications": [],
        "final_execution_plan": [],
        "key_risks_flagged": [],
        "minority_opinions": [],
        "summary": f"投票结果: {tally}{note}"
        + (f"（{n_ungrounded} 张赞成票未引用有效证据，标「{UNGROUNDED_LABEL}」不计入通过）" if n_ungrounded else ""),
    }


def _needs_discussion(reviews: dict[str, dict]) -> bool:
    """判断是否需要圆桌讨论

    P2-F（N-17）：平局判据**按实际有效票数动态算**，不再写死 2:2。
    写死 2:2 等于把"4 人委员会"焊进判据：委员数一变（缺票/加人/某轮只回来 3 票），
    真实的 3:1 分歧反而不触发圆桌，只剩信心差一条线在兜。用 `有效票数 // 2` 表示
    "没有任何一方过半"——4 票时是 2:2、3 票时 2:1 不算平局（已经过半）、5 票时 3:2 是平局。
    """
    reviews = reviews or {}
    votes = [r.get("vote", "abstain") for r in reviews.values()]
    approve = sum(1 for v in votes if v in ("approve", "approve_with_modification"))
    reject = sum(1 for v in votes if v == "reject")
    decided = approve + reject
    if decided >= 2 and max(approve, reject) * 2 <= decided:
        # 谁也没过半 = 僵持。4 票时 2:2 触发、3 票时 2:1 不触发（已过半）、5 票时 3:2 触发。
        # 弃权票在场（1 赞成 1 反对 1 弃权）同样触发。
        return True
    confidences = [r.get("confidence", 5) for r in reviews.values()]
    return bool(confidences and max(confidences) - min(confidences) >= 5)


# ─────────────────────────────────────────────────────────
# 背景资料补全（阶段 1.1）：把占位桩接真实数据
# ─────────────────────────────────────────────────────────


def _fmt_num(v, nd=2):
    try:
        if v is None or v == "":
            return None
        return round(float(v), nd)
    except (ValueError, TypeError):
        return None


def _gangtise_valuation_percentiles(ticker: str, market: str) -> dict | None:
    """取 Gangtise 估值分位（PE/PB/PEG 近3年窗内分位）供投委会估值段。仅 A股；同步、best-effort。

    直接走受控共享凭据（admin 双开关，缺则 None → 不加），不经 hub 异步（本函数在同步聚合链内）。
    返回如 {'pe_ttm_percentile': 8.6, 'pb_mrq_percentile': 9.0, ...}（只保留分位与值），失败/无覆盖 → None。
    """
    if market != "a_stock":
        return None
    try:
        from bottleneck_hunter.data_provider.data_source_catalog import resolve_gangtise_credentials

        creds = resolve_gangtise_credentials("")
        if not creds:
            return None
        ak, sk = creds
        from bottleneck_hunter.data_provider.gangtise_client import fetch_valuation
        from bottleneck_hunter.data_provider.providers import _map_gangtise_valuation

        mapped = _map_gangtise_valuation(fetch_valuation(ak, sk, ticker, market))
        if not mapped:
            return None
        # 键名去碰撞：Gangtise 的裸 `peg` 会覆盖上游 yfinance 的 `peg`（见 val["peg"]），
        # 违反"不破坏现有 yfinance 字段"约定 → 改名 peg_gts；pe_ttm/pb_mrq 与 yfinance 键
        # （trailing_pe/price_to_book）不同名，可安全叠加。
        out = {}
        for k, v in mapped.items():
            if k == "data_source" or v is None:
                continue
            out["peg_gts" if k == "peg" else k] = v
        return out or None
    except Exception:  # noqa: BLE001
        return None


def _gangtise_top_holders(ticker: str, market: str) -> list[dict] | None:
    """取 Gangtise 前十大股东供投委会拥挤度段。仅 A股；同步、best-effort（照 valuation 同款）。

    A股 store 十大股东恒空（yfinance 无 A股口径），补 Gangtise 存量持股。失败/无覆盖 → None。
    返回 [{name, pct}]（对齐 crowd["top_institutional_holders"] 现有结构，只取前 5）。
    """
    if market != "a_stock":
        return None
    try:
        from bottleneck_hunter.data_provider.data_source_catalog import resolve_gangtise_credentials

        creds = resolve_gangtise_credentials("")
        if not creds:
            return None
        ak, sk = creds
        from bottleneck_hunter.data_provider.gangtise_client import fetch_shareholder
        from bottleneck_hunter.data_provider.providers import _map_gangtise_shareholder

        mapped = _map_gangtise_shareholder(fetch_shareholder(ak, sk, ticker, market))
        holders = (mapped or {}).get("holders") or []
        out = [{"name": h.get("name", ""), "pct": _fmt_num(h.get("pct"))} for h in holders[:5] if h.get("name")]
        return out or None
    except Exception:  # noqa: BLE001
        return None


def build_ticker_background(store: WatchlistStore, ticker: str, entry_id: str, market: str) -> dict:
    """为单只标的聚合投委会所需的真实背景资料。

    返回 dict，键对应各委员 prompt 占位符：
      catalyst_data / valuation_data / sentiment_data / crowding_data
      / peer_comparison / sector_trends
    每项取数失败时降级为简短"暂无"文本，不阻断评审。
    """
    bg: dict = {}

    # 催化剂（成长投资人）
    try:
        bg["catalyst_data"] = store.get_catalysts_for_entry(entry_id, active_only=True) if entry_id else []
    except Exception:
        bg["catalyst_data"] = []

    # 估值（价值投资人）← company_profile.raw + 最新快照
    try:
        prof = store.get_company_profile(ticker) or {}
        raw = prof.get("raw", {}) if isinstance(prof.get("raw"), dict) else {}
        snap = store.get_latest_snapshot(ticker) or {}
        val = {
            "trailing_pe": _fmt_num(raw.get("trailingPE")),
            "forward_pe": _fmt_num(raw.get("forwardPE")),
            "price_to_book": _fmt_num(raw.get("priceToBook")),
            "price_to_sales": _fmt_num(raw.get("priceToSalesTrailing12Months")),
            "ev_to_ebitda": _fmt_num(raw.get("enterpriseToEbitda")),
            "peg": _fmt_num(raw.get("pegRatio") or raw.get("trailingPegRatio")),
            "profit_margin": _fmt_num(raw.get("profitMargins")),
            "roe": _fmt_num(raw.get("returnOnEquity")),
            "revenue_growth": _fmt_num(raw.get("revenueGrowth")),
            "current_price": _fmt_num(snap.get("close")),
            "market_cap": snap.get("market_cap") or raw.get("marketCap"),
            "sector": prof.get("sector", "") or raw.get("sector", ""),
        }
        bg["valuation_data"] = {k: v for k, v in val.items() if v is not None} or "暂无估值数据（未采集 profile）"
        # 估值分位增强（Gangtise valuation-analysis，免费，仅 A股有覆盖）：yfinance 只给当前 PE/PB，
        # 给不出「贵/便宜」的历史锚。补近 3 年窗内分位（0~100，越低越便宜），价值投资人 persona 的
        # 估值论证锚点。缺则不加（不破坏现有 yfinance 字段），非 A股静默跳过。
        vp = _gangtise_valuation_percentiles(ticker, market)
        if vp and isinstance(bg["valuation_data"], dict):
            bg["valuation_data"].update(vp)
    except Exception:
        bg["valuation_data"] = "暂无估值数据"

    # 情绪（逆向投资人）← 新闻情感 + 期权 PCR
    try:
        news = store.get_news(ticker, limit=15) or []
        scores = [n.get("sentiment_score") for n in news if isinstance(n.get("sentiment_score"), (int, float))]
        avg_sent = round(sum(scores) / len(scores), 3) if scores else None
        pos = sum(1 for n in news if n.get("sentiment") == "positive")
        neg = sum(1 for n in news if n.get("sentiment") == "negative")
        opts = store.get_options(ticker, limit=1) or []
        pcr = _fmt_num(opts[0].get("put_call_ratio")) if opts else None
        sent = {
            "news_count": len(news),
            "avg_sentiment_score": avg_sent,
            "positive_news": pos,
            "negative_news": neg,
            "put_call_ratio": pcr,
            "recent_headlines": sanitize_list([n.get("title", "") for n in news[:5] if n.get("title")]),
        }
        # 只过滤真正缺失（None/空列表），保留合法 0 值（如中性情绪、零正面新闻），
        # 否则"零正面新闻"与"未采集"无法区分
        bg["sentiment_data"] = {k: v for k, v in sent.items() if v not in (None, [])} or "暂无市场情绪数据"
    except Exception:
        bg["sentiment_data"] = "暂无市场情绪数据"

    # 拥挤度（逆向投资人）← 机构持仓 + 分析师评级分布 + 内部人交易
    try:
        holders = store.get_institutional_holders(ticker, limit=10, latest_only=True) or []
        ratings = store.get_analyst_ratings(ticker, limit=30) or []
        rating_dist: dict = {}
        for r in ratings:
            key = (r.get("rating", "") or "未知").lower()
            rating_dist[key] = rating_dist.get(key, 0) + 1
        insiders = store.get_insider_trades(ticker, limit=10) or []
        insider_buy = sum(
            1
            for t in insiders
            if "buy" in (t.get("transaction_type", "") or "").lower() or "购" in (t.get("transaction_type", "") or "")
        )
        insider_sell = len(insiders) - insider_buy
        crowd = {
            "top_institutional_holders": [
                {"name": h.get("holder_name", ""), "pct": _fmt_num(h.get("pct_held"))} for h in holders[:5]
            ],
            "analyst_rating_distribution": rating_dist or "无评级数据",
            "analyst_count": len(ratings),
            "insider_buy_count": insider_buy,
            "insider_sell_count": insider_sell,
        }
        # A股 store 十大股东恒空（yfinance 无 A股口径）→ 补 Gangtise 存量持股，非 A股静默跳过
        if not crowd["top_institutional_holders"]:
            gts_holders = _gangtise_top_holders(ticker, market)
            if gts_holders:
                crowd["top_institutional_holders"] = gts_holders
        bg["crowding_data"] = crowd
    except Exception:
        bg["crowding_data"] = "暂无持仓集中度数据"

    # 同业对比（价值投资人）← 同 sector 观察池标的估值轻量聚合
    try:
        sector = ""
        prof = store.get_company_profile(ticker) or {}
        sector = prof.get("sector", "")
        peers = []
        if sector:
            for e in store.list_all():
                tk = e.get("ticker", "")
                if not tk or tk == ticker or e.get("sector", "") != sector:
                    continue
                psnap = store.get_latest_snapshot(tk) or {}
                pprof = store.get_company_profile(tk) or {}
                praw = pprof.get("raw", {}) if isinstance(pprof.get("raw"), dict) else {}
                peers.append(
                    {
                        "ticker": tk,
                        "pe": _fmt_num(praw.get("trailingPE")),
                        "pb": _fmt_num(praw.get("priceToBook")),
                        "change_pct": _fmt_num(psnap.get("change_pct")),
                    }
                )
                if len(peers) >= 6:
                    break
        bg["peer_comparison"] = {"sector": sector, "peers": peers} if peers else "暂无同业对比数据"
    except Exception:
        bg["peer_comparison"] = "暂无同业对比数据"

    # 行业趋势（成长投资人）← 热点板块：占位，需独立采集，后续接入
    bg["sector_trends"] = "暂无行业趋势数据"

    return bg


# ─────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────


async def run_committee_review(
    store: WatchlistStore,
    pending_plans: list[dict],
    budget: BudgetTracker | None = None,
    market: str = "us_stock",
    force: bool = False,
) -> AsyncGenerator[dict, None]:
    """对待审执行计划逐一进行投委会评审。

    force=True 强制全部重评（用户在 UI 上主动点「重新评审」时用）；定时任务走默认，
    对「已通过且未变更」的计划跳过——见循环内的省流判据。
    """
    store = store.for_market(market)
    total = len(pending_plans)
    yield _sse("committee_start", total=total, message=f"投委会评审启动，共 {total} 条执行计划")

    macro = store.get_latest_macro_strategy()
    account = store.get_sim_account()
    positions = store.get_sim_positions(account.get("id"))

    from bottleneck_hunter.watchlist.decision_engine import _get_market_context_text

    active_markets = list(store.get_tickers_by_market().keys())
    market_ctx = _get_market_context_text(active_markets)

    # B2: 组合级风险（HHI/相关性/VaR/CVaR/beta）——供风险委员与逆向委员判断真实分散度
    try:
        from bottleneck_hunter.watchlist.decision_engine import _portfolio_risk_summary

        portfolio_risk = _portfolio_risk_summary(store, positions, account.get("total_equity", 100000))
    except Exception as e:
        logger.warning("投委会组合风险计算失败: %s", e)
        portfolio_risk = {}

    # 市场级基底：跨标的不变的部分（行情/宏观/账户/组合风险）+ 6 项标的级占位。
    # (C) 每 plan 循环内基于它【浅拷贝】重建 context，勿再对同一 dict 跨标的 .update()——否则某标的
    #     背景取数失败时会残留上一标的的估值/情绪/拥挤度（串味）。浅拷贝足够：循环内只【整体替换】
    #     这 6 个顶层键，从不就地改嵌套的 account_status/portfolio_risk（市场级只读）。
    base_context = {
        "market_context": market_ctx,
        "macro_summary": (macro.get("market_summary", "") if macro else "暂无宏观环境数据"),
        "account_status": {
            "total_equity": account.get("total_equity", 100000),
            "cash_balance": account.get("cash_balance", 100000),
            "positions": [
                {
                    "ticker": p["ticker"],
                    "shares": p.get("shares", 0),
                    "avg_cost": p.get("avg_cost", 0),
                    "market_value": p.get("market_value", 0),
                }
                for p in positions
            ],
        },
        "portfolio_risk": portfolio_risk or "暂无组合风险数据",
        "catalyst_data": [],
        "sector_trends": "暂无行业趋势数据",
        "valuation_data": {},
        "peer_comparison": "暂无同行业对比数据",
        "sentiment_data": "暂无市场情绪数据",
        "crowding_data": "暂无持仓集中度数据",
    }
    # 背景聚合失败时覆盖 6 项占位，让委员看到"本标的背景缺失"而非误用邻标的/含糊的"暂无"
    _BG_MISSING = {
        "catalyst_data": [],
        "sector_trends": "⚠️ 背景聚合失败，本标的无行业趋势数据",
        "valuation_data": "⚠️ 背景聚合失败，本标的无估值数据",
        "peer_comparison": "⚠️ 背景聚合失败，本标的无同业对比",
        "sentiment_data": "⚠️ 背景聚合失败，本标的无情绪数据",
        "crowding_data": "⚠️ 背景聚合失败，本标的无持仓集中度数据",
    }

    for idx, plan in enumerate(pending_plans, 1):
        plan_id = plan.get("id", "")
        ticker = plan.get("ticker", "unknown")
        exec_plan = plan.get("result_json", plan)

        yield _sse(
            "committee_plan_start",
            index=idx,
            total=total,
            ticker=ticker,
            plan_id=plan_id,
            message=f"评审 [{idx}/{total}] {ticker}...",
        )

        entry_id = plan.get("entry_id", "")
        plan_market = plan.get("market") or market

        # 2026-11 省流：投委会是单日最大的付费 token 来源（4 位委员 × 每票，分歧时再来一轮）。
        # 但定时任务每天都会把**同一批 pending** 再评审一遍——生产实测有单子被连续评审 6 次
        # （11-18~11-24），每次结论都是 approved，纯粹重复消耗。两条判据省掉这类调用：
        #   ① 硬止损单：规则风控，不靠投委会背书（自动执行侧 `_is_hard_stop` 本就绕过），评审无意义；
        #   ② 已有「通过」共识：这张单已经被委员会背书过且计划内容未变，重评不会改结论。
        # force=True（用户在 UI 主动点重新评审）时全部照跑。
        _rj = exec_plan if isinstance(exec_plan, dict) else {}
        if not force and _rj.get("_hard_stop"):
            yield _sse("committee_skipped", ticker=ticker, plan_id=plan_id, reason="hard_stop",
                       message=f"{ticker} 硬止损单由规则风控直接放行，跳过投委会（省 4 次 LLM 调用）")
            continue
        if not force:
            try:
                _prev_c = store.get_committee_consensus(plan_id) or {}
            except Exception:  # noqa: BLE001 —— 读不到就照常评审（宁可多花，不可漏审）
                _prev_c = {}
            if (_prev_c.get("final_verdict") or "") in ("approved", "approved_with_modifications"):
                yield _sse("committee_skipped", ticker=ticker, plan_id=plan_id, reason="already_approved",
                           message=f"{ticker} 已有通过结论且计划未变更，跳过重复评审（省 4 次 LLM 调用）")
                continue

        try:
            from bottleneck_hunter.watchlist.snapshot_binding import bind_snapshot

            if plan.get("snapshot_id") is None and plan.get("strategy_version") is None:
                raise ValueError("legacy unbound execution plan")
            bind_snapshot(
                snapshot_id=plan.get("snapshot_id"),
                strategy_version=plan.get("strategy_version"),
                strict=True,
                get_snapshot=store.for_market(plan_market).get_research_snapshot,
            )
        except Exception as e:
            logger.warning("执行计划父快照校验失败 %s: %s", ticker, e)
            yield _sse("committee_error", ticker=ticker, plan_id=plan_id, error="父快照绑定无效，跳过该计划")
            continue
        # 阶段 1.1：用真实数据填充该标的的背景资料（估值/情绪/拥挤度/同业/催化剂）
        # (C) 每标的从市场级基底浅拷贝重建，避免跨标的 .update() 残留上一标的背景
        context = dict(base_context)
        try:
            bg = build_ticker_background(store, ticker, entry_id, market)
            context.update(bg)
        except Exception as e:
            logger.warning("背景资料聚合失败 %s: %s", ticker, e)
            context.update(_BG_MISSING)  # 显式标注缺失，不沿用上一标的
        # P0-3：估值/行情字段登记证据 ID，委员赞成票须引用，否则「无据」不计通过
        ev_idx = EvidenceIndex()
        try:
            _snap = store.get_latest_snapshot(ticker) or {}
            _as_of = _snap.get("date", "")
            if isinstance(context.get("valuation_data"), dict):
                ev_idx.add_many(ticker, _as_of, context["valuation_data"])
            ev_idx.add_many(ticker, _as_of, {k: _snap.get(k) for k in ("close", "change_pct", "rsi_14", "volume")})
        except Exception as e:  # noqa: BLE001
            logger.debug("证据索引构建失败 %s: %s", ticker, e)

        # 券商研报预读材料（委员投票有据）：一次召回，4 委员共用。无 Gangtise 凭据→空文本，
        # 与未接入前逐字节一致。注：研报接口无评级/目标价字段，此处只附研报摘要（诚实标注）。
        try:
            from bottleneck_hunter.chain.evidence import gather_evidence

            ev = await gather_evidence(ticker, market, f"{ticker} 风险 竞争")
            context["research_evidence"] = ev or "暂无券商研报"
        except Exception as e:  # noqa: BLE001
            logger.debug("委员研报召回失败 %s: %s", ticker, e)
            context["research_evidence"] = "暂无券商研报"

        if budget and not budget.can_spend(estimated_tokens=15000):
            yield _sse("committee_error", ticker=ticker, error="预算不足，跳过后续评审")
            break

        from bottleneck_hunter.watchlist.stage_snapshot import save_stage_snapshot

        committee_binding = save_stage_snapshot(
            store,
            "committee",
            {
                "execution_plan": plan,
                "context": context,
                "evidence_index": ev_idx.rows,
                "parent_snapshot_id": plan.get("snapshot_id"),
                "parent_strategy_version": plan.get("strategy_version"),
            },
        )

        # ── 第 1 轮：4 位委员并行独立评审 ──
        tasks = [_review_single(m, exec_plan, context, ev_idx) for m in MEMBERS]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        reviews1: dict[str, dict] = {}
        for r in results:
            if isinstance(r, Exception):
                logger.warning("委员评审异常: %s", r)
                continue
            role = r.get("role", "unknown")
            reviews1[role] = r
            try:
                store.create_committee_review(
                    execution_plan_id=plan_id,
                    member_role=role,
                    model_provider=r.get("provider", ""),
                    model_name=r.get("model", ""),
                    result_json=r,
                    **committee_binding,
                )
            except Exception as e:
                logger.warning("保存委员评审失败 %s/%s: %s", ticker, role, e)

        yield _sse(
            "committee_round1_done",
            ticker=ticker,
            votes={role: r.get("vote", "abstain") for role, r in reviews1.items()},
            message=f"{ticker} 第 1 轮独立评审完成",
        )

        # H-18 独立性守卫：委员若挤在同一 provider（如都降级到 kimi/glm），
        # 交叉验证退化为"1 个模型算 N 次"，必须显式告警而非静默放行。
        #
        # P2-E（N-16）：告警本身拦不住任何东西 —— 生产实测 244 笔已评审计划中本守卫命中 22 笔
        # （9%），其中 6 笔拿到了 approved，全部是同 provider 委员互相背书的结果。
        # 交叉验证的全部价值就在"不同模型独立得出同一结论"，独立性缺失时这个前提不成立，
        # 结论与 needs_review（法定人数不足）同类：不是"委员会说不"，而是"没有可信的委员会"。
        # 故此处不再只是告警，而是把该计划按不可背书拦下（与 P0-A 同一出口，前端「已拦截」可见）。
        independence_blocked = False
        independence_reason = ""
        providers_used = [r.get("provider", "") for r in reviews1.values() if not r.get("error")]
        distinct_providers = {p for p in providers_used if p}
        if len(providers_used) >= 2 and len(distinct_providers) <= 1:
            # 拦截条件比告警严一档：provider 全空说明遥测缺失（provider_hint 未落库），
            # 证据不足以断定"同源串通"，拦下是凭空收紧真单；告警仍照发（本就该补遥测）。
            # 生产实测这两种口径命中同一批 22 笔（0 差异），收紧不损失覆盖面。
            named = [p for p in providers_used if p]
            if len(named) == len(providers_used) and len(set(named)) == 1:
                independence_blocked = True
                independence_reason = (
                    f"{len(providers_used)} 位委员集中于 {len(distinct_providers)} 个 provider"
                    f"（{next(iter(distinct_providers))}）"
                )
                # P1-5：把"为什么只剩一家"写进拒因。生产 10-20~10-28 有 13 笔已批准买入被这道闸
                # 拦下，拒因只写"独立性不足"，运维看不出是 qwen/kimi/glm 全部欠费导致的降级——
                # 于是这个闸看起来像 bug，实际是账号问题。这里附上各委员指定 provider 的禁用状态。
                _why = _provider_downgrade_reason(providers_used[0]) if providers_used else ""
                if _why:
                    independence_reason += f"；{_why}"
            logger.warning(
                "投委会独立性降级：%d 位委员均使用 provider=%s，交叉验证失去多样性",
                len(providers_used),
                next(iter(distinct_providers), "?"),
            )
            yield _sse(
                "committee_diversity_warning",
                ticker=ticker,
                provider_count=len(distinct_providers),
                member_count=len(providers_used),
                message=f"⚠ {ticker} 投委会 {len(providers_used)} 位委员集中于 "
                f"{len(distinct_providers)} 个 provider，独立性下降（结论仅供参考）",
            )

        # ── 第 2 轮：互相质疑，可改票（基于第 1 轮，需 ≥2 位有效委员才有意义）──
        # 优化：第 2 轮辩论是为化解分歧；若第 1 轮已**全票一致且信心接近**，辩论几无价值，
        # 直接跳过省 4 次 LLM 调用(约占单标的投委会 token 的 ~44%)。
        valid1 = {ro: r for ro, r in reviews1.items() if not r.get("error")}
        reviews2: dict[str, dict] = dict(reviews1)
        revised = []
        _distinct_votes = {r.get("vote", "abstain") for r in valid1.values()}
        _unanimous = len(valid1) >= 2 and len(_distinct_votes) == 1 and not _needs_discussion(valid1)
        if _unanimous:
            yield _sse(
                "committee_round2_skipped",
                ticker=ticker,
                vote=next(iter(_distinct_votes)),
                message=f"{ticker} 第 1 轮 {len(valid1)} 位委员全票一致"
                f"（{next(iter(_distinct_votes))}）且信心接近，跳过第 2 轮辩论省算力",
            )
        elif len(valid1) >= 2:
            yield _sse("committee_round2_start", ticker=ticker, message=f"{ticker} 第 2 轮辩论与质疑...")
            r2_tasks = [_review_round2(m, exec_plan, reviews1, ev_idx) for m in MEMBERS]
            r2_results = await asyncio.gather(*r2_tasks, return_exceptions=True)
            for r in r2_results:
                if isinstance(r, Exception) or not isinstance(r, dict):
                    continue
                role = r.get("role", "unknown")
                prev = reviews1.get(role, {})
                reviews2[role] = r
                if r.get("vote") != prev.get("vote"):
                    revised.append({"role": role, "from": prev.get("vote"), "to": r.get("vote")})
            yield _sse(
                "committee_round2_done",
                ticker=ticker,
                votes={role: r.get("vote", "abstain") for role, r in reviews2.items()},
                revised=revised,
                message=f"{ticker} 第 2 轮辩论完成" + (f"，{len(revised)} 位委员改票" if revised else "，无人改票"),
            )

        # 终票以第 2 轮为准
        reviews = reviews2
        # 投票预测记录用终票
        for role, r in reviews.items():
            try:
                store.record_prediction(
                    provider=r.get("provider", ""),
                    model=r.get("model", ""),
                    role_context=f"committee_{role}",
                    ticker=ticker,
                    prediction_type="vote",
                    prediction_value=r.get("vote", "abstain"),
                    market=market,
                )
            except Exception:
                logger.debug("record_prediction failed for committee %s", role)

        yield _sse(
            "committee_reviews_done",
            ticker=ticker,
            votes={role: r.get("vote", "abstain") for role, r in reviews.items()},
            message=f"{ticker} 评审完成（终票）",
        )

        # 判断是否需要圆桌讨论（基于第 2 轮终票）
        discussion_result = None
        if _needs_discussion(reviews):
            yield _sse("committee_discussion_start", ticker=ticker, message=f"{ticker} 意见分歧，启动圆桌讨论...")
            try:
                discussion_result = await _run_discussion(ticker, reviews, exec_plan)
                yield _sse(
                    "committee_discussion_done",
                    ticker=ticker,
                    consensus_reached=discussion_result.get("consensus_reached", False),
                    message=f"{ticker} 圆桌讨论完成",
                )
            except Exception as e:
                logger.warning("圆桌讨论失败: %s", e)
                yield _sse("committee_discussion_error", ticker=ticker, error=str(e))

        # 生成共识（按委员历史可信权重加权表决）
        weights = _member_weights(store, reviews, market)
        consensus_binding = save_stage_snapshot(
            store,
            "committee_consensus",
            {
                "parent_snapshot_id": committee_binding["snapshot_id"],
                "execution_plan": plan,
                "reviews1": reviews1,
                "reviews2": reviews2,
                "discussion": discussion_result,
                "weights": weights,
            },
        )
        try:
            consensus = await _build_consensus(reviews, discussion_result, weights)
        except Exception as e:
            logger.warning("共识生成失败: %s", e)
            consensus = _fallback_consensus(reviews, weights)

        try:
            store.create_committee_consensus(
                execution_plan_id=plan_id,
                result_json=consensus,
                **consensus_binding,
            )
        except Exception as e:
            logger.warning("保存共识失败 %s: %s", ticker, e)
            yield _sse("committee_error", ticker=ticker, plan_id=plan_id, error="保存共识失败，跳过该计划")
            continue

        # ── P0.5 投委会 gating：按共识结论实际动作 ──
        verdict_raw = consensus.get("final_verdict", "unknown")
        summary_text = consensus.get("summary", "")
        try:
            # 2026-11：减险豁免必须覆盖「独立性失效」这一支。原条件写成
            # `verdict != approved and (verdict != approved_with_modifications or independence_blocked)`，
            # 在「裁决 approved + 独立性失效」时第一条件为假整支跳过，直接落到下面的 elif 被拒——
            # 实测 11-17~11-24 A股 7 张卖出单（含 300938 -21%、300672 -18%）就是这样被拒的，
            # 与「减险永不被拦」直接矛盾。改为「裁决不是通过，或交叉验证失效」都保留待确认。
            risk_reducing = _is_risk_reducing(exec_plan)
            if risk_reducing and (verdict_raw != "approved" or independence_blocked):
                # 非对称否决：减险（卖出/减仓/硬止损）永不被投委会拦下——否决只能拦「加风险」。
                # 生产实测 10 张硬止损单被否 5 张，等于风控被评审委员会架空。保留 pending 交人工/自动执行。
                yield _sse(
                    "committee_gating",
                    ticker=ticker,
                    plan_id=plan_id,
                    action="kept_risk_reducing",
                    verdict=verdict_raw,
                    message=f"{ticker} 减险计划不受投委会否决（裁决 {verdict_raw}），保留待确认",
                )
            elif independence_blocked and verdict_raw in ("approved", "approved_with_modifications"):
                # P2-E（N-16）：本来要放行的结论，因委员独立性缺失而失去背书资格。
                # 只拦这两种裁决 —— rejected / needs_* 无论独立性如何都已被下面拦下，
                # 此处覆盖的正是"交叉验证失效却拿到了通行证"这个唯一的洞。
                store.reject_execution(
                    plan_id,
                    f"{store.BLOCK_MARKER_COMMITTEE} 委员独立性不足：{independence_reason}，"
                    f"交叉验证失效（原裁决 {verdict_raw} 不予采纳），须人工复核",
                )
                yield _sse(
                    "committee_gating",
                    ticker=ticker,
                    plan_id=plan_id,
                    action="blocked",
                    verdict=verdict_raw,
                    reason="independence",
                    message=f"{ticker} 投委会 {independence_reason}，交叉验证失效，"
                    f"{verdict_raw} 不予采纳，已移出待确认队列",
                )
            elif verdict_raw == "rejected":
                store.reject_execution(plan_id, f"{store.BLOCK_MARKER_COMMITTEE} {summary_text}")
                yield _sse(
                    "committee_gating",
                    ticker=ticker,
                    plan_id=plan_id,
                    action="blocked",
                    message=f"{ticker} 被投委会否决，已移出待确认队列",
                )
            elif verdict_raw == "approved_with_modifications":
                mods: dict = {}
                for m in consensus.get("consensus_modifications", []):
                    m_ticker = m.get("ticker")
                    if m_ticker and m_ticker != ticker:
                        continue
                    field = m.get("field", "")
                    val = m.get("modified")
                    if (
                        field in ("shares", "target_price", "limit_price", "execution_method", "method")
                        and val is not None
                    ):
                        mods[field] = val
                if mods:
                    ok = store.apply_committee_modifications(plan_id, mods)
                    if ok:
                        yield _sse(
                            "committee_gating",
                            ticker=ticker,
                            plan_id=plan_id,
                            action="modified",
                            modifications=mods,
                            message=f"{ticker} 已应用投委会修改: {mods}",
                        )
            elif verdict_raw != "approved":
                # P0-A（N-1）：非结论性裁决不得留作「可执行」。needs_review（法定人数不足）/
                # needs_discussion（权重持平）/ unknown（结果缺失）都意味着投委会没有背书这笔交易，
                # 此前它们既不否决也不拦，计划以 status=pending 静静躺着，自动执行一开就成交——
                # 等于「没人拍板」被当成「默认放行」。这里统一拦下，理由带原裁决便于事后追溯。
                store.reject_execution(
                    plan_id,
                    f"{store.BLOCK_MARKER_COMMITTEE} 结论不可背书：{verdict_raw}，须人工复核",
                )
                yield _sse(
                    "committee_gating",
                    ticker=ticker,
                    plan_id=plan_id,
                    action="blocked",
                    verdict=verdict_raw,
                    message=f"{ticker} 投委会未给出可背书结论（{verdict_raw}），已移出待确认队列，须人工复核",
                )
        except Exception as e:
            logger.warning("投委会 gating 动作失败 %s: %s", ticker, e)

        try:
            role_label = {m["role"]: m["label"] for m in MEMBERS}
            participants = [
                {
                    "role": r.get("role", ""),
                    "name": role_label.get(r.get("role", ""), r.get("name", "")),
                    "model": f"{r.get('provider', '')}/{r.get('model', '')}",
                }
                for r in reviews.values()
            ]

            # 阶段 1.3：构建完整会议 transcript（背景快照 + 各委员评审 + 圆桌讨论）
            transcript = []
            # 第 0 条：本次会议各委员读入的背景资料（透明化）
            transcript.append(
                {
                    "round": 0,
                    "role": "_background",
                    "name": "会议输入资料",
                    "data": {
                        "valuation_data": context.get("valuation_data"),
                        "sentiment_data": context.get("sentiment_data"),
                        "crowding_data": context.get("crowding_data"),
                        "peer_comparison": context.get("peer_comparison"),
                        "catalyst_data": context.get("catalyst_data"),
                        "sector_trends": context.get("sector_trends"),
                        "account_status": context.get("account_status"),
                        "macro_summary": context.get("macro_summary"),
                    },
                }
            )
            # 第 1 轮：各委员独立评审（真实首轮立场，用 reviews1 而非终票）
            for role, r in reviews1.items():
                transcript.append(
                    {
                        "round": 1,
                        "role": role,
                        "name": role_label.get(role, role),
                        "model": f"{r.get('provider', '')}/{r.get('model', '')}",
                        "provider": r.get("provider", ""),
                        "model_name": r.get("model", ""),
                        "weight": round(float(weights.get(role, 1.0)), 2),
                        "vote": r.get("vote", "abstain"),
                        "confidence": r.get("confidence", 5),
                        "content": r.get("overall_assessment", "") or "",
                        "key_concerns": r.get("key_concerns", []),
                        "suggestions": r.get("suggestions", []),
                        "strengths": r.get("strengths", []),
                        # 记录 LLM 调用错误，使"因系统错误弃权"可被前端区分于真实弃权
                        "error": r.get("error", ""),
                    }
                )
            # 第 2 轮：辩论后改票/终票（仅记录立场或理由确有变化的委员，避免重复）
            for role, r in reviews2.items():
                prev = reviews1.get(role, {})
                if r.get("vote") == prev.get("vote") and r.get("overall_assessment") == prev.get("overall_assessment"):
                    continue
                transcript.append(
                    {
                        "round": 2,
                        "role": role,
                        "name": role_label.get(role, role),
                        "model": f"{r.get('provider', '')}/{r.get('model', '')}",
                        "provider": r.get("provider", ""),
                        "model_name": r.get("model", ""),
                        "weight": round(float(weights.get(role, 1.0)), 2),
                        "vote": r.get("vote", "abstain"),
                        "confidence": r.get("confidence", 5),
                        "content": r.get("overall_assessment", "") or "",
                        "key_concerns": r.get("key_concerns", []),
                        "suggestions": r.get("suggestions", []),
                        "strengths": r.get("strengths", []),
                        "prev_vote": prev.get("vote", ""),
                        "error": r.get("error", ""),
                    }
                )
            # 圆桌讨论（如有分歧才触发）
            if discussion_result and not discussion_result.get("error"):
                transcript.append(
                    {
                        "round": 2,
                        "role": "_discussion",
                        "name": "圆桌讨论",
                        "content": discussion_result.get("reasoning", "")
                        or discussion_result.get("final_recommendation", {}).get("conditions", ""),
                        "consensus_reached": discussion_result.get("consensus_reached", False),
                        "key_agreement": discussion_result.get("key_agreement", ""),
                        "key_disagreement": discussion_result.get("key_disagreement", ""),
                        "minority_view": discussion_result.get("minority_view", {}),
                    }
                )

            model_predictions = [
                {
                    "role": role,
                    "name": role_label.get(role, role),
                    "provider": r.get("provider", ""),
                    "model": r.get("model", ""),
                    "vote": r.get("vote", "abstain"),
                    "confidence": r.get("confidence", 5),
                }
                for role, r in reviews.items()
            ]

            store.create_meeting_record(
                meeting_type="committee",
                title=f"投委会审议: {ticker} {plan.get('action', '')}",
                participants=participants,
                tickers_discussed=[ticker],
                final_verdict=consensus.get("final_verdict", ""),
                key_agreements=consensus.get("key_agreements", []),
                key_disagreements=consensus.get("minority_opinions", []),
                risk_warnings=consensus.get("key_risks_flagged", []),
                transcript_json=transcript,
                model_predictions=model_predictions,
                result_json=consensus,
                execution_plan_id=plan_id,
                market=market,
                **consensus_binding,
            )
        except Exception:
            logger.exception("create_meeting_record failed for committee %s", ticker)

        verdict = consensus.get("final_verdict", "unknown")
        yield _sse(
            "committee_plan_done",
            ticker=ticker,
            plan_id=plan_id,
            verdict=verdict,
            approval_rate=consensus.get("approval_rate", 0),
            summary=consensus.get("summary", ""),
            message=f"{ticker} 评审结果: {verdict}",
        )

        if budget:
            budget.record("committee", "multi", 15000, 6000, f"committee_{ticker}")

    yield _sse("committee_done", total=total, message=f"投委会评审完成，共处理 {total} 条执行计划")


# ─────────────────────────────────────────────────────────
# 用户交互质询（讨论后可质询任一委员，接受则改票 → 重算共识 → 重新 gating）
# ─────────────────────────────────────────────────────────

_VALID_VOTES = {"approve", "approve_with_modification", "reject", "abstain"}
# LLM 可能返回复数或 verdict 风格的票值，归一化到规范的成员票值
_VOTE_ALIASES = {
    "approve_with_modifications": "approve_with_modification",
    "approved_with_modifications": "approve_with_modification",
    "approved": "approve",
    "rejected": "reject",
    "abstained": "abstain",
}


def _reviews_from_transcript(transcript: list[dict]) -> dict[str, dict]:
    """从会议 transcript 重建每位委员的最新评审（取该 role 的最大 round，跳过质询条目）。"""
    by_role: dict[str, dict] = {}
    for t in transcript:
        role = t.get("role", "")
        if not role or role.startswith("_") or t.get("type") == "challenge":
            continue
        if t.get("round") not in (1, 2, 3):
            continue
        prev = by_role.get(role)
        if prev is None or t.get("round", 0) >= prev.get("_round", -1):
            by_role[role] = {
                "vote": t.get("vote", "abstain"),
                "confidence": t.get("confidence", 5),
                "overall_assessment": t.get("content", ""),
                "key_concerns": t.get("key_concerns", []),
                "provider": t.get("provider", ""),
                "model": t.get("model_name", ""),
                "_round": t.get("round", 0),
            }
    return by_role


def _is_risk_reducing(exec_plan) -> bool:
    """卖出/减仓/硬止损——只降低风险敞口的计划。"""
    if not isinstance(exec_plan, dict):
        return False
    return bool(exec_plan.get("_hard_stop")) or (exec_plan.get("action") or "").lower() in ("sell", "reduce")


def _regate_after_challenge(store, plan_id: str, verdict: str, consensus: dict, ticker: str) -> str:
    """质询改票后按新结论重新 gating 执行计划，返回动作标识。"""
    plan = store.get_execution_plan(plan_id)
    if not plan:
        return "plan_not_found"
    status = plan.get("status", "")
    if verdict not in ("approved", "approved_with_modifications") and _is_risk_reducing(plan.get("result_json") or {}):
        return "kept_risk_reducing"  # 非对称否决：减险计划不因改判被拦
    try:
        if verdict == "rejected":
            if status == "pending":
                store.reject_execution(plan_id, f"{store.BLOCK_MARKER_COMMITTEE} 用户质询后改判否决")
                return "rejected"
            return "kept_rejected" if status == "rejected" else "noop_not_pending"
        if verdict not in ("approved", "approved_with_modifications"):
            # P0-A（N-1）同构兜底：质询改票后若落到 needs_review / needs_discussion / unknown，
            # 同样不构成背书——按否决处理，且**不**恢复此前被否决的计划。
            if status in ("pending", "confirmed"):
                store.reject_execution(
                    plan_id,
                    f"{store.BLOCK_MARKER_COMMITTEE} 质询后结论不可背书：{verdict}，须人工复核",
                )
                return "rejected_not_decisive"
            return "kept_rejected" if status == "rejected" else "noop_not_pending"
        # 明确通过：若此前被投委会否决，恢复为 pending
        action = "kept_pending"
        if status == "rejected":
            store.restore_execution(plan_id)
            action = "restored"
        if verdict == "approved_with_modifications":
            mods: dict = {}
            for m in consensus.get("consensus_modifications", []) or []:
                if m.get("ticker") and ticker and m["ticker"] != ticker:
                    continue
                field = m.get("field")
                val = m.get("modified")
                if field in ("shares", "target_price", "method", "execution_method") and val is not None:
                    mods[field] = val
            if mods:
                store.apply_committee_modifications(plan_id, mods)
        return action
    except Exception as e:
        logger.warning("质询后 re-gating 失败 %s: %s", plan_id, e)
        return "regate_error"


async def challenge_member(
    store: WatchlistStore,
    *,
    meeting_id: str,
    role: str,
    user_message: str,
    market: str = "us_stock",
) -> dict:
    """用户对某委员发起质询。委员可被说服而改票；改票则重算加权共识并重新 gating。

    返回 {ok, response, accept_user_point, vote_changed, old_vote, new_vote,
          verdict, approval_rate, gating_action} 或 {error}。
    """
    store = store.for_market(market)
    user_message = (user_message or "").strip()
    if not user_message:
        return {"error": "质询内容为空"}

    rec = store.get_meeting_record(meeting_id)
    if not rec or rec.get("meeting_type") != "committee":
        return {"error": "投委会会议记录不存在"}

    member = next((m for m in MEMBERS if m["role"] == role), None)
    if not member:
        return {"error": f"未知委员: {role}"}

    transcript = rec.get("transcript_json", []) or []
    member_entries = [
        t for t in transcript if t.get("role") == role and t.get("type") != "challenge" and t.get("round") in (1, 2, 3)
    ]
    if not member_entries:
        return {"error": "该委员无评审记录，无法质询"}
    latest = max(member_entries, key=lambda t: t.get("round", 0))
    old_vote = latest.get("vote", "abstain")
    tickers = rec.get("tickers_discussed", []) or []
    ticker = tickers[0] if tickers else ""

    original_review = {
        "vote": old_vote,
        "confidence": latest.get("confidence", 5),
        "overall_assessment": latest.get("content", ""),
        "key_concerns": latest.get("key_concerns", []),
    }

    chain = _build_llm_chain(member)
    if not chain:
        return {"error": "无可用 LLM"}

    prompt = (
        _load_prompt("committee_challenge")
        .replace("{member_label}", member["label"])
        .replace("{ticker}", ticker or "该标的")
        .replace("{original_review}", json.dumps(original_review, ensure_ascii=False))
        .replace("{user_message}", user_message)
    )
    try:
        response, provider, model = await _invoke_with_retry(chain, prompt, role)
        result = extract_json_object(response)
    except Exception as e:
        logger.warning("委员 %s 质询失败: %s", role, e)
        return {"error": f"委员未能回应: {e}"}

    new_vote = result.get("new_vote", old_vote) or old_vote
    new_vote = _VOTE_ALIASES.get(new_vote, new_vote)
    if new_vote not in _VALID_VOTES:
        new_vote = old_vote
    member_response = result.get("response", "") or ""
    new_conf = result.get("new_confidence", original_review["confidence"])
    revised = result.get("revised_assessment", "") or original_review["overall_assessment"]
    vote_changed = new_vote != old_vote

    # transcript 始终追加质询记录
    transcript.append(
        {
            "round": 3,
            "role": role,
            "name": latest.get("name", role),
            "type": "challenge",
            "user_message": user_message,
            "response": member_response,
            "accept_user_point": bool(result.get("accept_user_point", False)),
            "old_vote": old_vote,
            "new_vote": new_vote,
            "vote_changed": vote_changed,
            "provider": provider,
            "model_name": model,
            "model": f"{provider}/{model}",
        }
    )
    # 改票则追加一条 round-3 修订评审（供概览/共识取最新票）
    if vote_changed:
        transcript.append(
            {
                "round": 3,
                "role": role,
                "name": latest.get("name", role),
                "provider": provider,
                "model_name": model,
                "model": f"{provider}/{model}",
                "weight": latest.get("weight", 1.0),
                "vote": new_vote,
                "confidence": new_conf,
                "content": revised,
                "key_concerns": original_review["key_concerns"],
                "prev_vote": old_vote,
                "revised_by_challenge": True,
            }
        )

    consensus = rec.get("result_json", {})
    if not isinstance(consensus, dict):
        consensus = {}
    gating_action = "none"

    if vote_changed:
        reviews_by_role = _reviews_from_transcript(transcript)
        weights = _member_weights(store, reviews_by_role, market)
        new_consensus = _fallback_consensus(reviews_by_role, weights)
        consensus = dict(consensus)
        consensus["final_verdict"] = new_consensus["final_verdict"]
        consensus["approval_rate"] = new_consensus["approval_rate"]
        consensus["vote_detail"] = new_consensus["vote_detail"]
        consensus["member_weights"] = new_consensus["member_weights"]
        base_summary = consensus.get("summary", "") or ""
        consensus["summary"] = (
            base_summary + f"\n[用户质询] {member['label']} 由「{old_vote}」改为「{new_vote}」，"
            f"重算结论：{new_consensus['final_verdict']}（加权通过率 {new_consensus['approval_rate']}%）。"
        )
        plan_id = rec.get("execution_plan_id", "")
        if plan_id:
            gating_action = _regate_after_challenge(store, plan_id, new_consensus["final_verdict"], consensus, ticker)

    store.update_meeting_review(
        meeting_id,
        transcript_json=transcript,
        result_json=consensus,
        final_verdict=consensus.get("final_verdict", rec.get("final_verdict", "")),
    )

    return {
        "ok": True,
        "role": role,
        "member_label": member["label"],
        "response": member_response,
        "accept_user_point": bool(result.get("accept_user_point", False)),
        "vote_changed": vote_changed,
        "old_vote": old_vote,
        "new_vote": new_vote,
        "verdict": consensus.get("final_verdict", rec.get("final_verdict", "")),
        "approval_rate": consensus.get("approval_rate"),
        "gating_action": gating_action,
    }


def _selfcheck() -> None:
    """assert 自检：主模型瞬态失败会重试 max_retry 次；备用模型只试一次即快速切换。"""

    class _Boom:
        def __init__(self):
            self.calls = 0

        def invoke(self, *a, **k):
            self.calls += 1
            raise RuntimeError("rate limit exceeded")  # 瞬态

    class _OK:
        def __init__(self):
            self.calls = 0

        def invoke(self, *a, **k):
            self.calls += 1

            class _R:
                content = "ok"

            return _R()

    # 主模型瞬态失败(retry 2) → 备用成功：主被调 2 次，备用 1 次
    primary, backup = _Boom(), _OK()
    chain = [(primary, "deepseek", "d"), (backup, "qwen", "q")]
    content, prov, _ = asyncio.run(_invoke_with_retry(chain, "hi", "risk_officer", max_retry=2))
    assert content == "ok" and prov == "qwen", (content, prov)
    assert primary.calls == 2, f"主模型应重试 max_retry=2 次，实际 {primary.calls}"

    # 备用模型也瞬态失败：应只试 1 次即切下一个（不再在备用上重试 2×）——防"慢模型拖时间"
    b0, b1, ok = _Boom(), _Boom(), _OK()
    chain2 = [(b0, "deepseek", "d"), (b1, "qwen", "q"), (ok, "glm", "g")]
    content2, prov2, _ = asyncio.run(_invoke_with_retry(chain2, "hi", "risk_officer", max_retry=2))
    assert content2 == "ok" and prov2 == "glm", (content2, prov2)
    assert b0.calls == 2, f"主模型重试 2 次，实际 {b0.calls}"
    assert b1.calls == 1, f"备用模型应只试 1 次即切换，实际 {b1.calls}"
    print(f"committee selfcheck OK; primary_retries={b0.calls} backup_calls={b1.calls}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    _selfcheck()
