#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lead_radar/llm_advisor.py — DeepSeek V4.1 痛点诊断与零推销味首触达草稿生成器

特点：
  1. 纯 Python 标准库 urllib 直连 DeepSeek 官方 API（支持显式 thinking: {"type": "disabled"}，首字快、费用极低）
  2. 自动从环境变量 DEEPSEEK_API_KEY 或 Windows HKCU 注册表读取密钥（绝不打印/落盘密钥）
  3. 严格输出结构化 JSON；单条成本估算精确到分，配合外层日预算硬顶防失控
"""
from __future__ import annotations

import json
import os
import re
import ssl
import urllib.request
from typing import Any

DEEPSEEK_URL = os.environ.get("LEAD_RADAR_LLM_URL", "https://api.deepseek.com/v1/chat/completions").strip()
DEEPSEEK_MODEL = os.environ.get("LEAD_RADAR_LLM_MODEL", "deepseek-flash").strip()
EST_CNY_PER_1K_TOKENS = 0.002  # 保守估算（deepseek-flash 实际约 ¥0.001-0.002/1K）


def load_deepseek_api_key() -> str:
    k = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if k:
        return k
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as rk:
                val, _ = winreg.QueryValueEx(rk, "DEEPSEEK_API_KEY")
                if str(val).strip():
                    return str(val).strip()
        except OSError:
            pass
    return ""


def _extract_json_obj(raw_text: str) -> dict[str, Any]:
    s = (raw_text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", s)
    if m:
        obj = json.loads(m.group(0))
        if isinstance(obj, dict):
            return obj
    raise ValueError("LLM did not return a valid JSON object")


def _offline_diagnose(signal: dict[str, Any], track_cfg: dict[str, Any]) -> tuple[dict[str, Any], float]:
    """Deterministic offline advisor used ONLY in unit tests or when explicitly requested with --offline."""
    title = str(signal.get("title") or "")
    rule_score = int(signal.get("rule_score") or 50)
    assets = track_cfg.get("proof_assets") or []
    first_asset = assets[0] if assets else {"id": "none", "url": ""}
    lang = track_cfg.get("language") or "zh"
    if lang == "en":
        draft = (
            f"Saw your post about \"{title[:60]}\". A common reason character drift happens after ~15 turns is "
            f"system prompt rules getting diluted by chat history. Keeping character constraints pinned separately "
            f"from scene context helps a lot—happy to share the setup I use if helpful."
        )
    else:
        draft = (
            f"看到你发的「{title[:50]}」。这类问题最容易踩的坑是前置边界没量化、直接套重框架导致排查困难。"
            f"建议先用 20–50 题固定测试集跑通对照基线，再决定要不要上重型组件；如果需要，我可以把之前实测整理的排雷清单和轻量代码发你参考。"
        )
    return (
        {
            "poster_role": "stuck_user_seeking_help",
            "intent_score": min(92, max(45, rule_score)),
            "pain_summary": f"离线规则评估：帖子涉及「{title[:48]}」相关痛点或合作机会。",
            "why_pay_or_try": "命中领域关键词与痛点信号（离线启发式模式，非真模型评估）。",
            "matched_asset": str(first_asset.get("id") or "none"),
            "matched_asset_url": str(first_asset.get("url") or ""),
            "outreach_draft": draft,
        },
        0.0,
    )


def diagnose_and_draft(
    signal: dict[str, Any],
    track_cfg: dict[str, Any],
    *,
    api_key: str | None = None,
    offline: bool = False,
    timeout: float = 25.0,
) -> tuple[dict[str, Any], float]:
    """
    Evaluate a single candidate signal and draft a non-spammy first reply.
    Returns (diagnosis_dict, estimated_cost_cny).
    """
    if offline:
        return _offline_diagnose(signal, track_cfg)

    key = (api_key or load_deepseek_api_key()).strip()
    if not key:
        raise RuntimeError("DEEPSEEK_API_KEY not found in environment or HKCU registry")

    assets = track_cfg.get("proof_assets") or []
    assets_desc = "\n".join(
        f"- id={a['id']} | 名称={a['name']} | 链接={a['url']} | 适用={a['fit_for']}"
        for a in assets
    )
    lang = track_cfg.get("language") or "zh"
    src_l = str(signal.get("source") or "").lower()
    title_str = str(signal.get("title") or "")
    cjk_count = sum(1 for ch in title_str if "\u4e00" <= ch <= "\u9fff")
    use_en_draft = (lang == "en") or (src_l == "datax:upwork") or (cjk_count == 0 and len(title_str) >= 12)
    draft_lang_rule = (
        "outreach_draft 必须使用自然地道的英文（若为 Upwork 外包单，写成专业克制的 Freelance Proposal 开场白，直接回应需求与交付证明；若为海外社区帖，像同行创作者/开发者），控制在 60–120 词，绝不能像垃圾机器人。"
        if use_en_draft
        else "outreach_draft 必须使用自然真诚的简体中文（像有经验的独立工程师热心排雷），控制在 90–160 字，严禁营销话术和硬广感。"
    )

    system_prompt = (
        "你是一位极其挑剔、反感广告和营销号的独立 AI 产品与工程获客顾问。\n"
        "你的首要职责是【严格区分需求方（真正想买/找人/卡住求助的人）与供给方（广告、卖课、培训引流、自媒体科普干货、外包商自荐、SaaS软广）】。\n"
        "【硬性反广告铁律（宁可淘汰100条，绝不放进1条广告或科普帖！）】：\n"
        "- 凡是自媒体科普/干货笔记/自问自答引流文（例如标题像《XX工作流先懂》《生产级RAG白板上没画出来的坑》《为什么还要建知识库？》、作者名像“XX笔记/XX学院/XX增长”、或用“想转AI方向听过很多遍但串不起来”当钩子诱导转行/卖课的），poster_role 必须标为 kol_or_content_sharing 或 ad_or_course_promo，intent_score 必须 <= 25！\n"
        "- 凡是外包公司/个人自荐接单（“承接开发/接外包/低价定制”）、SaaS/开源项目自宣（“I built / launching / 欢迎试用”）、招聘坐班、纯新闻搬运、同行经验探讨（不是找人干活也不是急寻工具替代），一律给 <= 35 分直接淘汰！\n"
        "- 严禁以“虽是内容分享/科普但可以去评论区蹭流量建立信任”为理由给高分！只有发帖人【本人】处于真实需求方位置（发外包/找合作/有预算/真实卡住求助/急寻替代工具），才允许给 >= 65 分。\n"
        "打分标准：\n"
        "- 80-100（buyer_outsourcing / 强痛点 stuck_user_seeking_help）：明确外包/兼职/付费咨询需求，或发帖人本人明确在求替代工具/求排雷方案；\n"
        "- 65-79（stuck_user_seeking_help）：发帖人本人在具体工程或创作中真实卡住求助（如 RAG 表格切碎、vLLM 报错、C.AI OOC 换替代品），绝非自媒体科普或软文；\n"
        "- 0-35（ad_or_course_promo / kol_or_content_sharing / peer_or_news）：任何广告、卖课、科普笔记、自问自答、自荐、新闻或同行闲聊。\n"
        "必须仅输出一个合法 JSON 对象，字段如下：\n"
        "{\n"
        '  "poster_role": "必须严格从以下5选1: buyer_outsourcing | stuck_user_seeking_help | ad_or_course_promo | kol_or_content_sharing | peer_or_news",\n'
        '  "intent_score": 0到100的整数（若 poster_role 不是前两者，必须<=35；若命中比稿风险或重游戏美术非核心短板，须如实扣分并控制在<=78）,\n'
        '  "pain_summary": "一句话简体中文拆解发帖人的真实痛点或诉求（<=45字）",\n'
        '  "why_pay_or_try": "一句话简体中文说明为什么值得触达（或为何判定为广告/科普淘汰）及风险边界（<=65字）",\n'
        '  "risk_flags": ["从『疑似海选比稿』『重美术/非工程主赛道』『预算偏紧』『需求模糊』『广告/科普软文』中按需选取，无则空数组 []"],\n'
        '  "matched_asset": "从下方资产列表中选最匹配的 id，无合适则填 none",\n'
        '  "outreach_draft": "可直接人工审核后发出的首条回复/私信草稿（若淘汰可留空字符串）"\n'
        "}\n"
        + draft_lang_rule
    )

    neg_bound = str(track_cfg.get("negative_boundaries") or "").strip()
    user_prompt = (
        f"【我方能力与定位】\n{track_cfg.get('offering_summary')}\n\n"
        + (f"【我方负向能力边界与接单风控红线（必须严格参考！）】\n{neg_bound}\n\n" if neg_bound else "")
        + f"【可自然引用的真实证明资产（仅在高度相关时顺带提及，不强塞链接）】\n{assets_desc}\n\n"
        f"【待评估公开帖子】\n"
        f"- 来源：{signal.get('source')}\n"
        f"- 作者：{signal.get('author')}\n"
        f"- 标题：{signal.get('title')}\n"
        f"- 标签：{', '.join(str(x) for x in (signal.get('tags') or []))}\n"
        f"- 正文摘录：{signal.get('snippet')}\n"
        f"- 原帖链接：{signal.get('url')}\n"
    )

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.1,
        "max_tokens": 550,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        DEEPSEEK_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "AgentLeadRadar/1.0",
        },
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))

    content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
    usage = data.get("usage") or {}
    total_tokens = int(usage.get("total_tokens") or max(200, (len(user_prompt) + len(content)) * 0.6))
    est_cost = round((total_tokens / 1000.0) * EST_CNY_PER_1K_TOKENS, 6)

    parsed = _extract_json_obj(content)
    score = max(0, min(100, int(parsed.get("intent_score") or 0)))
    poster_role = str(parsed.get("poster_role") or "unknown").strip().lower()
    raw_flags = parsed.get("risk_flags")
    risk_flags = [str(x).strip()[:24] for x in raw_flags if str(x).strip()][:4] if isinstance(raw_flags, list) else []

    # Hard deterministic gate: non-demand roles (ads, courses, KOL content sharing, news) NEVER qualify!
    allowed_roles = {"buyer_outsourcing", "stuck_user_seeking_help"}
    if poster_role not in allowed_roles or any("广告" in f or "软文" in f or "科普" in f for f in risk_flags):
        score = min(score, 35)
        if "广告/科普软文" not in risk_flags and poster_role in ("ad_or_course_promo", "kol_or_content_sharing"):
            risk_flags.append("广告/科普软文")

    matched_id = str(parsed.get("matched_asset") or "none").strip()
    asset_url_map = {str(a["id"]): str(a["url"]) for a in assets}
    if matched_id not in asset_url_map:
        matched_id = "none"

    return (
        {
            "poster_role": poster_role,
            "intent_score": score,
            "pain_summary": str(parsed.get("pain_summary") or "").strip()[:140],
            "why_pay_or_try": str(parsed.get("why_pay_or_try") or "").strip()[:180],
            "risk_flags": risk_flags,
            "matched_asset": matched_id,
            "matched_asset_url": asset_url_map.get(matched_id, ""),
            "outreach_draft": str(parsed.get("outreach_draft") or "").strip()[:1800],
        },
        est_cost,
    )
