#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/datax_bilibili_fetch.py — B 站云端防风控字幕 + 热评兜底采集器（v1.0）

用途：
  当云端 wb-a 或本机直连 B 站遭遇 412 风控、无 CC 字幕或需抓取高赞热评时，
  通过 DataXAPI 官方只读接口一次性拿回「视频元信息 + 音频转写全文 + 热门评论」。
  全套调用实耗约 $0.008（约 ¥0.06），内置 --budget 与 X-Max-Price 双层防烧钱硬锁。

零第三方依赖（纯 Python 3 标准库）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DX_BASE = "https://api.dataxapi.com"
DEFAULT_BUDGET = 0.05
HARD_BUDGET_CEILING = 0.08
UA = "WBBilibiliFetch/1.0"
BV_RE = re.compile(r"(BV1[0-9A-Za-z]{9})")


def clamp_budget(val: float) -> float:
    try:
        b = float(val)
    except (TypeError, ValueError):
        b = DEFAULT_BUDGET
    return max(0.004, min(HARD_BUDGET_CEILING, round(b, 4)))


def extract_bvid(url_or_id: str) -> str:
    m = BV_RE.search(url_or_id or "")
    return m.group(1) if m else ""


def resolve_short_url(url: str, timeout: float = 10.0) -> str:
    s = (url or "").strip()
    if extract_bvid(s):
        return s
    if "b23.tv" not in s.lower():
        return s
    try:
        req = urllib.request.Request(s, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return str(resp.geturl() or s)
    except Exception:
        return s


def _pick(obj: Any, *paths: str, default: Any = "") -> Any:
    for p in paths:
        cur = obj
        ok = True
        for part in p.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, "", []):
            return cur
    return default


def _http_get_json(url: str, params: dict[str, Any], headers: dict[str, str], timeout: int = 45) -> dict[str, Any]:
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    full_url = f"{url}?{qs}" if qs else url
    req = urllib.request.Request(full_url, headers=headers, method="GET")
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_bilibili_bundle(
    url_or_id: str,
    *,
    budget: float = DEFAULT_BUDGET,
    with_transcript: bool = True,
    with_comments: bool = True,
    max_comments: int = 15,
    poll_timeout_sec: int = 90,
    api_key: str | None = None,
    http_get=_http_get_json,
) -> dict[str, Any]:
    raw_in = (url_or_id or "").strip()
    if not raw_in:
        return {"ok": False, "error": "url_or_id 不能为空"}

    key = (api_key if api_key is not None else os.environ.get("DATAXAPI_API_KEY", "")).strip()
    if not key:
        return {"ok": False, "error": "未检测到 DATAXAPI_API_KEY 环境变量"}

    limit = clamp_budget(budget)
    resolved_url = resolve_short_url(raw_in)
    bvid = extract_bvid(resolved_url)

    spent = 0.0
    balance_after = None
    calls = 0
    errors: list[str] = []

    def _call(path: str, params: dict[str, Any], tag: str, price_cap: float, charge_check: bool = True) -> dict[str, Any]:
        nonlocal spent, balance_after, calls
        if charge_check and (spent + price_cap > limit + 1e-9):
            errors.append(f"预算上限拦截（已花 ${spent:.4f} / 上限 ${limit:.4f}），跳过 {path}")
            return {}
        idem = "bili-" + hashlib.sha1(
            f"{tag}:{path}:{json.dumps(params, sort_keys=True, ensure_ascii=False)}".encode("utf-8")
        ).hexdigest()[:20]
        headers = {
            "Authorization": f"Bearer {key}",
            "X-Max-Price": str(price_cap),
            "Idempotency-Key": idem,
            "User-Agent": UA,
        }
        try:
            data = http_get(DX_BASE + path, params, headers, 45)
        except urllib.error.HTTPError as e:
            body_err = ""
            try:
                body_err = e.read().decode("utf-8", errors="replace")[:160]
            except Exception:
                pass
            errors.append(f"{tag} HTTP {e.code} {body_err}".strip())
            return {}
        except Exception as e:
            errors.append(f"{tag} 异常: {e}")
            return {}

        calls += 1
        billing = _pick(data, "meta.billing", default={}) or {}
        try:
            amt = float(_pick(billing, "amount", "cost", "price", default=0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if amt > 0:
            spent = round(spent + amt, 6)
        bal = _pick(billing, "balance_after", default=None)
        if bal not in (None, ""):
            try:
                balance_after = round(float(bal), 4)
            except (TypeError, ValueError):
                pass
        return data if isinstance(data, dict) else {}

    # 1) Video metadata ($0.002)
    meta_params = {"id": bvid} if bvid else {"url": resolved_url}
    meta_resp = _call("/v1/bilibili/videos/get", meta_params, "bili.meta", price_cap=0.005)
    meta_data = _pick(meta_resp, "data.item", "data", default={})
    if not isinstance(meta_data, dict):
        meta_data = {}
    if not bvid:
        bvid = extract_bvid(str(_pick(meta_data, "id", "bvid", "url", default="")))

    video_info = {
        "bvid": bvid,
        "url": str(_pick(meta_data, "url", default=f"https://www.bilibili.com/video/{bvid}" if bvid else resolved_url)),
        "title": str(_pick(meta_data, "title", default="")).strip(),
        "author": str(_pick(meta_data, "author.name", "owner.name", "author", default="")).strip(),
        "published_at": str(_pick(meta_data, "published_at", "created_at", default=""))[:19],
        "duration_sec": _pick(meta_data, "duration", "duration_seconds", default=""),
        "description": str(_pick(meta_data, "description", "desc", default="")).strip()[:800],
        "metrics": {
            "views": _pick(meta_data, "metrics.views", "views", default=""),
            "likes": _pick(meta_data, "metrics.likes", "likes", default=""),
            "comments": _pick(meta_data, "metrics.comments", "comments", default=""),
        },
    }

    # 2) Video transcript ($0.0038/min; polls free if long video returns async job)
    transcript_text = ""
    transcript_segments: list[dict[str, Any]] = []
    if with_transcript:
        tr_params = {"id": bvid} if bvid else {"url": resolved_url}
        tr_cap = round(max(0.004, min(limit - spent - 0.002, 0.045)), 4)
        tr_resp = _call("/v1/bilibili/videos/transcript/get", tr_params, "bili.transcript", price_cap=tr_cap)
        tr_data = _pick(tr_resp, "data.item", "data", default={})
        if isinstance(tr_data, dict) and tr_data.get("job") and not _pick(tr_data, "text", "transcript", "segments"):
            job_id = str(tr_data["job"])
            deadline = time.time() + max(10, poll_timeout_sec)
            while time.time() < deadline:
                time.sleep(4)
                prev_errs = len(errors)
                poll_resp = _call(
                    "/v1/bilibili/videos/transcript/get",
                    {"job": job_id},
                    "bili.transcript.poll",
                    price_cap=tr_cap,
                    charge_check=False,
                )
                if len(errors) > prev_errs:
                    break
                tr_data = _pick(poll_resp, "data.item", "data", default={})
                if isinstance(tr_data, dict) and (_pick(tr_data, "text", "transcript", "segments") or tr_data.get("status") in ("completed", "failed")):
                    break
                tr_data = _pick(poll_resp, "data.item", "data", default={})
                if isinstance(tr_data, dict) and (_pick(tr_data, "text", "transcript", "segments") or tr_data.get("status") in ("completed", "failed")):
                    break
        if isinstance(tr_data, dict):
            raw_segs = _pick(tr_data, "segments", "lines", "utterances", default=[])
            if isinstance(raw_segs, list):
                for seg in raw_segs:
                    if isinstance(seg, dict):
                        txt = str(_pick(seg, "text", "content", default="")).strip()
                        if txt:
                            transcript_segments.append({
                                "start": _pick(seg, "start", "start_ms", "from", default=""),
                                "text": txt,
                            })
            transcript_text = str(_pick(tr_data, "text", "transcript", "full_text", default="")).strip()
            if not transcript_text and transcript_segments:
                transcript_text = "\n".join(s["text"] for s in transcript_segments)

    # 3) Popular comments ($0.002)
    comments: list[dict[str, Any]] = []
    if with_comments and bvid:
        cm_resp = _call(
            "/v1/bilibili/videos/comments/list",
            {"id": bvid, "sort": "popular", "limit": max(5, min(30, max_comments))},
            "bili.comments",
            price_cap=0.005,
        )
        raw_cm = _pick(cm_resp, "data.items", "data.comments", "data", default=[])
        if isinstance(raw_cm, list):
            for c in raw_cm[:max_comments]:
                if not isinstance(c, dict):
                    continue
                txt = str(_pick(c, "text", "content", "message", default="")).strip()
                if not txt:
                    continue
                comments.append({
                    "author": str(_pick(c, "author.name", "author.username", "user.name", "author", default="")).strip()[:40],
                    "likes": _pick(c, "metrics.likes", "likes", "like", default=0),
                    "published_at": str(_pick(c, "published_at", "created_at", default=""))[:19],
                    "text": txt[:400],
                })

    ok = bool(video_info["title"] or transcript_text or comments)
    return {
        "ok": ok,
        "bvid": bvid,
        "video": video_info,
        "transcript_chars": len(transcript_text),
        "transcript": transcript_text,
        "segments_count": len(transcript_segments),
        "comments_count": len(comments),
        "comments": comments,
        "budget_usd": limit,
        "spent_usd": round(spent, 4),
        "balance_after_usd": balance_after,
        "calls": calls,
        "errors": errors,
    }


def render_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"B 站 DataXAPI 兜底抓取失败：{res.get('error') or '；'.join(res.get('errors') or ['无数据'])}"
    v = res.get("video") or {}
    m = v.get("metrics") or {}
    lines = [
        f"# {v.get('title') or res.get('bvid') or 'B站视频'}",
        "",
        f"- **BV号 / 链接**：`{res.get('bvid') or '未知'}` ｜ {v.get('url') or ''}",
        f"- **UP主 / 发布时间**：{v.get('author') or '未知'} ｜ {v.get('published_at') or '未知'}",
        f"- **互动数据**：播放 {m.get('views') or '—'} / 点赞 {m.get('likes') or '—'} / 评论 {m.get('comments') or '—'}",
        f"- **DataXAPI 实耗**：**${res.get('spent_usd', 0):.4f}**（预算上限 ${res.get('budget_usd', 0):.2f}）"
        + (f" ｜ 账户余额 ${res['balance_after_usd']:.4f}" if res.get("balance_after_usd") is not None else ""),
    ]
    if res.get("errors"):
        lines.append(f"- **提示**：{'；'.join(res['errors'])}")
    if v.get("description"):
        lines.extend(["", "## 视频简介", "", v["description"]])
    lines.extend(["", f"## 音频转写全文（共 {res.get('transcript_chars', 0)} 字）", ""])
    lines.append(res.get("transcript") or "（未获取到转写文本）")
    lines.extend(["", f"## 高赞热评（Top {res.get('comments_count', 0)}）", ""])
    for i, c in enumerate(res.get("comments") or [], 1):
        lines.append(f"{i}. **{c.get('author') or '匿名'}**（赞 {c.get('likes', 0)} · {c.get('published_at') or ''}）：{c.get('text')}")
    return "\n".join(lines) + "\n"


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="B 站云端防风控字幕 + 热评 DataXAPI 兜底采集器")
    ap.add_argument("--url", required=True, help="B 站链接（支持 b23.tv 短链 / bilibili.com/video/BV... / 纯 BV 号）")
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET, help=f"预算上限 USD（默认 {DEFAULT_BUDGET}，硬封顶 {HARD_BUDGET_CEILING}）")
    ap.add_argument("--no-transcript", action="store_true", help="跳过字幕转写")
    ap.add_argument("--no-comments", action="store_true", help="跳过热评抓取")
    ap.add_argument("--max-comments", type=int, default=15, help="最多抓取热评条数")
    ap.add_argument("--format", choices=("md", "json"), default="md", help="输出格式")
    ap.add_argument("--out", default="", help="可选：把结果写入指定文件路径")
    args = ap.parse_args()

    res = fetch_bilibili_bundle(
        args.url,
        budget=args.budget,
        with_transcript=not args.no_transcript,
        with_comments=not args.no_comments,
        max_comments=args.max_comments,
    )
    text_out = json.dumps(res, ensure_ascii=False, indent=2) if args.format == "json" else render_markdown(res)
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text_out, encoding="utf-8", newline="\n")
    print(text_out)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
