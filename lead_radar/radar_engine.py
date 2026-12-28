#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lead_radar/radar_engine.py — 双轨 Agent 获客雷达统一引擎与 CLI

流水线（AI Native 四刀 + 确定性外壳）：
  1. 公开只读 API/RSS 并发/隔离采集（单源超时绝不拖垮整轮）
  2. SQLite 永久去重 + 确定性规则前置降噪评分（零 Token 消耗）
  3. 严格按双轨配额（70% 国内接单 / 30% 海外 Lieny）取 Top N 送 DeepSeek V4.1 深度诊断与写稿
  4. 日预算硬熔断（默认 ¥2.0/天，单次约 ¥0.03–0.15）
  5. 落盘 SQLite WAL + 原子刷新 leads.json 供云端工作台桌/移动端一键审阅复制
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from llm_advisor import diagnose_and_draft, load_deepseek_api_key
from scorer import score_signal, select_candidates_by_quota
from sources import fetch_all_public_signals
from store import LeadRadarStore, now_iso

DEFAULT_PROFILES_PATH = HERE / "profiles.json"
DEFAULT_DATA_DIR = Path(
    os.environ.get(
        "LEAD_RADAR_DATA_DIR",
        "./data/lead_radar",
    )
)


def load_profiles(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else DEFAULT_PROFILES_PATH
    return json.loads(p.read_text(encoding="utf-8"))


def run_scan(
    *,
    data_dir: str | Path | None = None,
    profiles_path: str | Path | None = None,
    runner: str = "local",
    max_llm: int | None = None,
    offline: bool = False,
    timeout: float = 8.0,
    merge_json_first: bool = True,
) -> dict[str, Any]:
    profiles = load_profiles(profiles_path)
    tracks = profiles.get("tracks") or {}
    min_intent = int(profiles.get("min_intent_score") or 58)
    max_age_days = int(profiles.get("max_age_days") or 14)
    daily_cap = float(profiles.get("daily_budget_cny_cap") or 2.0)
    daily_dx_cap = float(profiles.get("daily_datax_usd_cap") or 0.05)

    store = LeadRadarStore(data_dir or DEFAULT_DATA_DIR)
    try:
        if merge_json_first and store.json_path.is_file():
            store.merge_from_json(store.json_path)

        dx_spent_today = store.today_datax_spent_usd()
        dx_remaining = max(0.0, round(daily_dx_cap - dx_spent_today, 4))
        raw_signals, source_status, datax_spent_usd = fetch_all_public_signals(
            timeout=timeout,
            remaining_datax_usd=dx_remaining,
        )

        # Deterministic pre-filter + deduplication (including same-author cross-posts)
        rule_passed: list[dict[str, Any]] = []
        skipped_seen = 0
        batch_author_titles: set[tuple[str, str, str]] = set()
        for sig in raw_signals:
            sid = str(sig.get("signal_id") or "")
            if not sid or store.is_seen(sid):
                skipped_seen += 1
                continue
            track_id = str(sig.get("track") or "")
            tcfg = tracks.get(track_id)
            if not tcfg:
                continue
            auth = str(sig.get("author") or "").strip().lower()
            norm_title = "".join(ch for ch in str(sig.get("title") or "").strip().lower() if ch.isalnum())[:48]
            if store.has_duplicate_author_post(track=track_id, author=auth, title=str(sig.get("title") or "")):
                skipped_seen += 1
                continue
            if auth and len(norm_title) >= 10:
                bkey = (track_id, auth, norm_title)
                if bkey in batch_author_titles:
                    skipped_seen += 1
                    continue
                batch_author_titles.add(bkey)
            rscore, reasons, rej = score_signal(sig, tcfg, max_age_days=max_age_days)
            if rej is not None:
                continue
            enriched = dict(sig)
            enriched["rule_score"] = rscore
            enriched["rule_reasons"] = reasons
            rule_passed.append(enriched)

        candidates = select_candidates_by_quota(rule_passed, profiles, max_total=max_llm)

        api_key = "" if offline else load_deepseek_api_key()
        use_offline = offline or (not api_key)
        llm_mode = "offline" if use_offline else "deepseek_live"

        spent_today = store.today_spent_cny()
        run_cost = 0.0
        llm_evaluated = 0
        new_qualified = 0
        llm_errors: list[str] = []
        newly_added_leads: list[dict[str, Any]] = []

        # Budget pre-check: estimate max ¥0.015 per candidate to cap batch safely
        remaining_budget = max(0.0, daily_cap - spent_today)
        if remaining_budget <= 0.005:
            llm_errors.append(f"daily_budget_cap_reached({daily_cap} CNY)")
            candidates_to_run = []
        else:
            candidates_to_run = candidates

        def _eval_one(cand: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, float, str | None]:
            track_id = str(cand["track"])
            tcfg = tracks[track_id]
            try:
                diag, cost = diagnose_and_draft(
                    cand,
                    tcfg,
                    api_key=api_key,
                    offline=use_offline,
                )
                return cand, diag, cost, None
            except Exception as e:
                return cand, None, 0.0, f"{cand['signal_id']}: {type(e).__name__}: {str(e)[:100]}"

        eval_results: list[tuple[dict[str, Any], dict[str, Any] | None, float, str | None]] = []
        if candidates_to_run:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(candidates_to_run))) as ex:
                eval_results = list(ex.map(_eval_one, candidates_to_run))

        for cand, diag, cost, err in eval_results:
            if err or diag is None:
                if err:
                    llm_errors.append(err)
                continue
            track_id = str(cand["track"])
            tcfg = tracks[track_id]
            llm_evaluated += 1
            run_cost += cost
            intent = int(diag.get("intent_score") or 0)
            poster_role = str(diag.get("poster_role") or "stuck_user_seeking_help").strip().lower()
            is_demand_role = poster_role in ("buyer_outsourcing", "stuck_user_seeking_help")
            is_dup_author = store.has_duplicate_author_post(
                track=track_id,
                author=str(cand.get("author") or ""),
                title=str(cand.get("title") or ""),
            )
            qualified = (
                is_demand_role
                and (not is_dup_author)
                and intent >= min_intent
                and bool(diag.get("outreach_draft"))
            )
            store.mark_seen(
                signal_id=cand["signal_id"],
                track=track_id,
                source=cand["source"],
                url=cand["url"],
                rule_score=int(cand["rule_score"]),
                qualified=qualified,
            )
            if qualified:
                lid = f"LEAD-{datetime.datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
                lead_rec = {
                    "lead_id": lid,
                    "signal_id": cand["signal_id"],
                    "track": track_id,
                    "track_label": str(tcfg.get("label") or track_id),
                    "source": cand["source"],
                    "title": cand["title"],
                    "url": cand["url"],
                    "author": cand.get("author") or "unknown",
                    "published_at": cand.get("published_at") or now_iso(),
                    "snippet": cand.get("snippet") or "",
                    "rule_score": int(cand["rule_score"]),
                    "intent_score": intent,
                    "pain_summary": diag["pain_summary"],
                    "why_pay_or_try": diag["why_pay_or_try"],
                    "matched_asset": diag["matched_asset"],
                    "matched_asset_url": diag["matched_asset_url"],
                    "outreach_draft": diag["outreach_draft"],
                    "contacts": cand.get("contacts") or [],
                    "risk_flags": diag.get("risk_flags") or [],
                    "status": "NEW",
                    "note": "",
                }
                if store.upsert_lead(lead_rec):
                    new_qualified += 1
                    newly_added_leads.append(lead_rec)

        run_summary = {
            "run_id": f"SCAN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}",
            "ran_at": now_iso(),
            "runner": runner,
            "llm_mode": llm_mode,
            "raw_fetched": len(raw_signals),
            "skipped_seen": skipped_seen,
            "rule_passed": len(rule_passed),
            "llm_evaluated": llm_evaluated,
            "new_qualified": new_qualified,
            "est_cost_cny": round(run_cost, 6),
            "datax_spent_usd": round(datax_spent_usd, 6),
            "sources": source_status,
            "llm_errors": llm_errors[:5],
        }
        store.record_run(run_summary)
        snapshot = store.export_snapshot()
        return {
            "ok": True,
            "run": run_summary,
            "summary": snapshot["summary"],
            "new_leads": newly_added_leads,
            "json_path": str(store.json_path),
        }
    finally:
        store.close()


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Dual-Track AI Lead Radar Engine")
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="Directory for lead_radar.sqlite3 & leads.json")
    ap.add_argument("--profiles", default=str(DEFAULT_PROFILES_PATH), help="Path to profiles.json")
    ap.add_argument("--runner", default="local", help="Runner label (local / cloud_cron / workbench_manual)")
    ap.add_argument("--max-llm", type=int, default=None, help="Max candidates sent to LLM per scan")
    ap.add_argument("--offline", action="store_true", help="Use deterministic offline advisor (unit tests only)")
    ap.add_argument("--timeout", type=float, default=8.0, help="Per-source HTTP timeout in seconds")
    args = ap.parse_args()

    res = run_scan(
        data_dir=args.data_dir,
        profiles_path=args.profiles,
        runner=args.runner,
        max_llm=args.max_llm,
        offline=args.offline,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
