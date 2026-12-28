#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lead_radar/scorer.py — 确定性前置降噪与高意图评分器（零 Token 消耗）

职责：
  1. 淘汰过期帖（> max_age_days）、纯坐班招聘/广告水帖与零相关噪音
  2. 计算 0-100 确定性 rule_score（领域关键词 + 痛点/付费意图词 + 时效加分 + 来源权重 - 噪音扣分）
  3. 严格按双轨配额（默认 70% 国内接单 / 30% 海外 Lieny）截断 Top N 送入 DeepSeek 深度诊断，
     把每日 API 成本死锁在 ¥0.3 以内。
"""
from __future__ import annotations

import datetime
import math
from typing import Any


def parse_iso_utc(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc)
    except Exception:
        return None


def age_hours(published_at: str | None, now: datetime.datetime | None = None) -> float:
    ref = now or datetime.datetime.now(datetime.timezone.utc)
    dt = parse_iso_utc(published_at)
    if dt is None:
        return 72.0
    delta = (ref - dt).total_seconds() / 3600.0
    return max(0.0, delta)


def score_signal(
    signal: dict[str, Any],
    track_cfg: dict[str, Any],
    *,
    max_age_days: int = 14,
    now: datetime.datetime | None = None,
) -> tuple[int, list[str], str | None]:
    """
    Returns (rule_score 0..100, matched_reasons, reject_reason_or_None).
    """
    title = str(signal.get("title") or "")
    snippet = str(signal.get("snippet") or "")
    author = str(signal.get("author") or "")
    url_l = str(signal.get("url") or "").lower()
    tags_text = " ".join(str(t) for t in (signal.get("tags") or []))
    text = f"{title}\n{tags_text}\n{snippet}".lower()
    title_l = title.lower()
    author_l = author.lower()

    hrs = age_hours(signal.get("published_at"), now=now)
    if hrs > max_age_days * 24.0:
        return 0, [], f"stale>{max_age_days}d"

    pos_kws = [str(k).lower() for k in (track_cfg.get("positive_keywords") or [])]
    pain_kws = [str(k).lower() for k in (track_cfg.get("pain_intent_keywords") or [])]
    neg_kws = [str(k).lower() for k in (track_cfg.get("negative_keywords") or [])]
    risk_kws = [str(k).lower() for k in (track_cfg.get("risk_keywords") or [])]
    ad_kws = [str(k).lower() for k in (track_cfg.get("ad_promo_keywords") or [])]
    kol_author_kws = [str(k).lower() for k in (track_cfg.get("kol_author_keywords") or [])]
    social_buyer_kws = [str(k).lower() for k in (track_cfg.get("buyer_required_for_social") or [])]

    pos_hits = [k for k in pos_kws if k and k in text]
    title_pos_hits = [k for k in pos_kws if k and k in title_l]
    pain_hits = [k for k in pain_kws if k and k in text]
    neg_hits = [k for k in neg_kws if k and k in text]
    risk_hits = [k for k in risk_kws if k and k in text]
    ad_hits = [k for k in ad_kws if k and k in text]
    kol_author_hits = [k for k in kol_author_kws if k and k in author_l]

    source = str(signal.get("source") or "").lower()
    is_social_feed = source in ("datax:xiaohongshu", "datax:zhihu", "juejin") or source.startswith("devto:")

    # Hard rejection: automated bot / CVE / news-archive repos on GitHub
    if source in ("github_cn", "github_if") or source.startswith("gh_repo:"):
        if any(b in url_l or b in author_l for b in ("news-bot", "cve-vuln", "vuln-archive", "daily-news", "[bot]")):
            return 0, [], "bot_or_archive_repo"

    # Hard rejection: obvious supply-side ads, bootcamps, KOL marketing accounts, or self-promo
    has_explicit_budget_buyer = any(w in text for w in ("预算", "外包：", "外包:", "找人做", "寻外包", "找外包", "有偿求助"))
    if ad_hits and not has_explicit_budget_buyer:
        if is_social_feed or len(ad_hits) >= 2 or any(k in title_l for k in ad_hits):
            return 0, [], f"ad_or_promo_filtered({','.join(ad_hits[:3])})"
    if kol_author_hits and is_social_feed and not has_explicit_budget_buyer:
        return 0, [], f"kol_author_filtered({','.join(kol_author_hits[:2])})"

    # Social content platforms (XHS/Zhihu/Juejin/Dev.to) are >80% supply-side marketing/tutorials:
    # require explicit buyer or help-seeker language, never pass pure commentary/clickbait!
    if is_social_feed and social_buyer_kws:
        buyer_hits = [k for k in social_buyer_kws if k and k in text]
        if not buyer_hits:
            return 0, [], "social_no_buyer_or_help_intent"

    # Source-specific baseline (paid freelance/demand boards > Q&A/issues > social content feeds)
    source_bonus = 0
    if source == "datax:upwork":
        source_bonus = 18
    elif source in ("v2ex:outsourcing", "eleduck"):
        source_bonus = 14
    elif source in ("datax:google_search", "datax:reddit_sub"):
        source_bonus = 12
    elif source == "datax:reddit" or source.startswith("gh_repo:") or source == "intfiction":
        source_bonus = 10
    elif source in ("v2ex:qna", "datax:zhihu", "datax:x", "github_cn", "github_if"):
        source_bonus = 8
    elif source.startswith("hn:") or source.startswith("itch:"):
        source_bonus = 6
    elif source == "datax:xiaohongshu":
        source_bonus = 4

    # Hard rejection: no domain match at all
    if not pos_hits:
        return 0, [], "no_domain_keyword"

    # Strong penalty for full-time onsite HR / spam without project/consulting intent
    has_project_override = any(w in text for w in ("外包", "兼职", "顾问", "项目合作", "短期", "按项目", "远程"))
    if len(neg_hits) >= 2 and not has_project_override:
        return 0, [], f"noise_filtered({','.join(neg_hits[:3])})"

    score = 18 + source_bonus
    score += min(32, len(set(pos_hits)) * 8 + len(set(title_pos_hits)) * 6)
    score += min(30, len(set(pain_hits)) * 10)

    # Recency bonus
    if hrs <= 24.0:
        score += 14
    elif hrs <= 72.0:
        score += 8
    elif hrs <= 168.0:
        score += 3

    # Mild penalty if a single negative/ad keyword appeared on non-social boards
    if neg_hits and not has_project_override:
        score -= 14 * len(neg_hits)
    if ad_hits and not has_explicit_budget_buyer:
        score -= 18 * len(ad_hits)

    # Commercial risk / non-core-specialty penalty (still surfaced if strong, but tagged & capped!)
    if risk_hits:
        score -= min(22, 8 * len(set(risk_hits)))

    # Engagement nuance: very early posts (0-12 replies) have higher chance your reply is seen!
    eng = int(signal.get("engagement") or 0)
    if 0 <= eng <= 12:
        score += 4
    elif eng > 80:
        score -= 6

    if source == "datax:google_search":
        score = min(score, 84)
    score = max(0, min(100, int(round(score))))
    reasons: list[str] = []
    if pos_hits:
        reasons.append("领域:" + "/".join(list(dict.fromkeys(pos_hits))[:4]))
    if pain_hits:
        reasons.append("痛点:" + "/".join(list(dict.fromkeys(pain_hits))[:4]))
    if hrs <= 24.0:
        reasons.append("24h内新帖")
    if risk_hits:
        reasons.append("风控提示:" + "/".join(list(dict.fromkeys(risk_hits))[:3]))
    if score < 38:
        return score, reasons, "low_rule_score"
    return score, reasons, None


def select_candidates_by_quota(
    scored_signals: list[dict[str, Any]],
    profiles: dict[str, Any],
    *,
    max_total: int | None = None,
) -> list[dict[str, Any]]:
    """Select top rule-scored candidates honoring track quota ratios (e.g. 70% CN / 30% Overseas)."""
    cap = int(max_total or profiles.get("max_llm_candidates_per_scan") or 15)
    tracks = profiles.get("tracks") or {}

    by_track: dict[str, list[dict[str, Any]]] = {}
    for item in scored_signals:
        t = str(item.get("track") or "")
        by_track.setdefault(t, []).append(item)
    for arr in by_track.values():
        arr.sort(key=lambda x: (-int(x.get("rule_score") or 0), age_hours(x.get("published_at"))))

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    # First pass: honor track quotas while capping per-source dominance (max 4 per source)
    source_counts: dict[str, int] = {}
    for track_id, cfg in tracks.items():
        ratio = float(cfg.get("quota_ratio") or 0.5)
        quota = max(1, int(math.floor(cap * ratio + 0.5)))
        pool = by_track.get(track_id) or []
        taken = 0
        for item in pool:
            if taken >= quota:
                break
            sid = str(item.get("signal_id") or "")
            src = str(item.get("source") or "")
            if not sid or sid in used_ids:
                continue
            if src and source_counts.get(src, 0) >= 4:
                continue
            selected.append(item)
            used_ids.add(sid)
            if src:
                source_counts[src] = source_counts.get(src, 0) + 1
            taken += 1
        # If diversity cap left quota unfilled, backfill from same track
        if taken < quota:
            for item in pool:
                if taken >= quota:
                    break
                sid = str(item.get("signal_id") or "")
                if sid and sid not in used_ids:
                    selected.append(item)
                    used_ids.add(sid)
                    taken += 1

    # Backfill remaining slots with highest-scoring leftovers across tracks
    if len(selected) < cap:
        leftovers = [
            it for it in scored_signals
            if str(it.get("signal_id") or "") not in used_ids
        ]
        leftovers.sort(key=lambda x: (-int(x.get("rule_score") or 0), age_hours(x.get("published_at"))))
        for item in leftovers:
            if len(selected) >= cap:
                break
            selected.append(item)
            used_ids.add(str(item.get("signal_id") or ""))

    return selected[:cap]
