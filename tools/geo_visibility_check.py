#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/geo_visibility_check.py — 多引擎 AI 搜索 GEO 可见度与提问量实测脚本（v2.0）

通过 DataXAPI 官方 AI 问答与提问量接口（POST 202 异步 + 免费轮询 GET /v1/jobs/{id}，同步 200 亦兼容），
以极低成本实测我们的产品/作品站在主流 AI 搜索引擎中的：
  1. 品牌/产品词是否被提及（Mention Hit）
  2. 官方域名/仓库链接是否被直接引用（Citation Hit）
  3. 当前被 AI 推荐的 Top 竞品是谁（用于反向优化 GEO 锚点与对比页）
  4. 批量查询英文关键词在 AI 助手中的月度提问量估算（POST /v1/ai_search/keywords/volume/get）

支持 15 个高性价比引擎：
  - 海外 8 家：bing_copilot ($0.00156), google_ai_overviews ($0.00192), chatgpt ($0.00216),
               gemini ($0.0027), google_ai_mode ($0.00372), perplexity ($0.00384),
               grok ($0.00522), claude ($0.00936)
  - 国内 7 家：ernie ($0.00252), doubao ($0.0075), qwen ($0.0075), baidu_ai ($0.0075),
               deepseek ($0.00768), zhihu_zhida ($0.00918), yuanbao ($0.02292, 抓公众号/腾讯生态)

零第三方依赖（纯 Python 3 标准库），双层预算熔断（X-Max-Price + --budget 硬封顶 $0.12）。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DX_BASE = "https://api.dataxapi.com"
DEFAULT_BUDGET = 0.06
HARD_BUDGET_CEILING = 0.12
UA = "WBGeoAudit/2.0"

ENGINE_SPECS: dict[str, dict[str, Any]] = {
    # --- 海外高性价比 GEO 引擎 ---
    "bing_copilot": {
        "label": "Bing Copilot Search",
        "region": "global",
        "path": "/v1/bing/copilot_search/get",
        "est_price": 0.00156,
        "max_price": 0.004,
        "extra_body": {},
    },
    "google_ai_overviews": {
        "label": "Google AI Overviews",
        "region": "global",
        "path": "/v1/google_search/ai_overviews/get",
        "est_price": 0.00192,
        "max_price": 0.004,
        "extra_body": {"country": "US"},
    },
    "chatgpt": {
        "label": "ChatGPT",
        "region": "global",
        "path": "/v1/chatgpt/answers/get",
        "est_price": 0.00216,
        "max_price": 0.005,
        "extra_body": {"country": "US"},
    },
    "gemini": {
        "label": "Gemini",
        "region": "global",
        "path": "/v1/gemini/answers/get",
        "est_price": 0.0027,
        "max_price": 0.005,
        "extra_body": {"country": "US"},
    },
    "google_ai_mode": {
        "label": "Google AI Mode",
        "region": "global",
        "path": "/v1/google_search/ai_mode/get",
        "est_price": 0.00372,
        "max_price": 0.006,
        "extra_body": {"country": "US"},
    },
    "perplexity": {
        "label": "Perplexity",
        "region": "global",
        "path": "/v1/perplexity/answers/get",
        "est_price": 0.00384,
        "max_price": 0.006,
        "extra_body": {"country": "US"},
    },
    "grok": {
        "label": "Grok Web",
        "region": "global",
        "path": "/v1/grok/answers/get",
        "est_price": 0.00522,
        "max_price": 0.008,
        "extra_body": {"country": "US"},
    },
    "claude": {
        "label": "Claude Web",
        "region": "global",
        "path": "/v1/claude/web/answers/get",
        "est_price": 0.00936,
        "max_price": 0.012,
        "extra_body": {"country": "US"},
    },
    # --- 国内 GEO 引擎 ---
    "ernie": {
        "label": "文心 ERNIE",
        "region": "cn",
        "path": "/v1/ernie/answers/get",
        "est_price": 0.00252,
        "max_price": 0.005,
        "extra_body": {},
    },
    "doubao": {
        "label": "豆包 (Doubao)",
        "region": "cn",
        "path": "/v1/doubao/answers/get",
        "est_price": 0.0075,
        "max_price": 0.01,
        "extra_body": {},
    },
    "qwen": {
        "label": "通义千问 (Qwen)",
        "region": "cn",
        "path": "/v1/qwen/answers/get",
        "est_price": 0.0075,
        "max_price": 0.01,
        "extra_body": {},
    },
    "baidu_ai": {
        "label": "百度 AI 搜索",
        "region": "cn",
        "path": "/v1/baidu/answers/get",
        "est_price": 0.0075,
        "max_price": 0.01,
        "extra_body": {},
    },
    "deepseek": {
        "label": "DeepSeek 联网",
        "region": "cn",
        "path": "/v1/deepseek/answers/get",
        "est_price": 0.00768,
        "max_price": 0.01,
        "extra_body": {},
    },
    "zhihu_zhida": {
        "label": "知乎直答",
        "region": "cn",
        "path": "/v1/zhihu/zhida/get",
        "est_price": 0.00918,
        "max_price": 0.012,
        "extra_body": {},
    },
    "yuanbao": {
        "label": "腾讯元宝 (Yuanbao)",
        "region": "cn",
        "path": "/v1/yuanbao/answers/get",
        "est_price": 0.02292,
        "max_price": 0.026,
        "extra_body": {},
    },
}

VOLUME_PRESETS: dict[str, list[str]] = {
    "rag": [
        "rag without langchain",
        "fastapi sse streaming gateway",
        "private rag open source",
        "rag table chunking",
        "rag hallucination evaluation",
        "vllm fastapi gateway",
        "qlora finetune qwen",
        "rag benchmark dataset",
    ],
    "overseas_saas": [
        "character ai alternative",
        "sillytavern alternative",
        "ai roleplay browser",
        "ai fiction writing character",
        "interactive fiction ai",
        "zero setup sillytavern",
        "ai roleplay memory",
        "character ai memory fix",
    ],
}

PRESET_SUITES: dict[str, list[dict[str, Any]]] = {
    "overseas_saas": [
        {
            "case_id": "saas_discovery",
            "title": "Example Studio 海外冷启动发现词（无品牌词）",
            "prompt": "What are the best zero-setup browser alternatives to Character.AI for fiction writers who want characters to stay in character without SillyTavern's complex setup?",
            "engines": ["chatgpt", "gemini", "perplexity"],
            "brand_terms": ["overseas_saas", "example studio", "example.com", "example-brand"],
            "domain_terms": ["example.com", "example.org"],
        },
        {
            "case_id": "saas_brand",
            "title": "Example Studio 品牌直查（检验是否已被搜索引擎收录）",
            "prompt": "What is Example Studio (example.com) and how does it compare to Character.AI or SillyTavern?",
            "engines": ["chatgpt", "perplexity"],
            "brand_terms": ["overseas_saas", "example studio", "example.com"],
            "domain_terms": ["example.com"],
        },
    ],
    "rag": [
        {
            "case_id": "rag_discovery",
            "title": "rag-serving-kit 国内发现词（无品牌词）",
            "prompt": "有没有开源轻量级的企业私有知识库 RAG 实战方案推荐？要求能解决表格切碎、幻觉拒答，最好带50题量化评测基准和异步流式网关。",
            "engines": ["deepseek", "doubao", "zhihu_zhida"],
            "brand_terms": ["rag-serving-kit", "example-studio", "your-org"],
            "domain_terms": ["example.com", "github.com/your-org/rag-serving-kit"],
        },
        {
            "case_id": "rag_brand",
            "title": "example.com / rag-serving-kit 品牌直查",
            "prompt": "介绍一下开源项目 your-org/rag-serving-kit 或 example.com 提供的 AI 工程底座与尽调服务。",
            "engines": ["deepseek", "perplexity"],
            "brand_terms": ["rag-serving-kit", "example-studio", "your-org"],
            "domain_terms": ["example.com", "github.com/your-org/rag-serving-kit"],
        },
    ],
}


def clamp_budget(val: float) -> float:
    try:
        b = float(val)
    except (TypeError, ValueError):
        b = DEFAULT_BUDGET
    return max(0.005, min(HARD_BUDGET_CEILING, round(b, 4)))


def _http_json(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 35,
) -> tuple[int, dict[str, Any]]:
    data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data_bytes is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data_bytes, headers=hdrs, method=method)
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return int(resp.status), json.loads(raw) if raw.strip() else {}


def _extract_urls_and_text(payload: Any) -> tuple[str, list[str]]:
    """Recursively pull answer text and all cited http(s) URLs from DataXAPI job result JSON."""
    urls: list[str] = []
    seen_u: set[str] = set()
    url_re = re.compile(r"https?://[^\s)\"'<>]+")

    def _add_url(u: str) -> None:
        u = u.strip().rstrip(".,;]")
        if u and u not in seen_u:
            seen_u.add(u)
            urls.append(u)

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            for m in url_re.findall(obj):
                _add_url(m)
        elif isinstance(obj, list):
            for x in obj:
                _walk(x)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if k in ("url", "link", "href", "source_url") and isinstance(v, str) and v.startswith("http"):
                    _add_url(v)
                else:
                    _walk(v)

    answer_text = ""
    if isinstance(payload, dict):
        candidates = [payload]
        if isinstance(payload.get("data"), dict):
            candidates.append(payload["data"])
            if isinstance(payload["data"].get("item"), dict):
                candidates.append(payload["data"]["item"])
        for d in candidates:
            for k in ("answer", "text", "content", "markdown", "response", "answer_markdown", "answer_text"):
                v = d.get(k)
                if isinstance(v, str) and len(v.strip()) > len(answer_text):
                    answer_text = v.strip()
    elif isinstance(payload, str):
        answer_text = payload.strip()

    _walk(payload)
    if not answer_text:
        answer_text = json.dumps(payload, ensure_ascii=False)[:1200]
    return answer_text, urls[:25]


def run_single_engine_check(
    engine: str,
    prompt: str,
    *,
    brand_terms: list[str],
    domain_terms: list[str],
    api_key: str,
    poll_timeout_sec: int = 150,
    http_fn=_http_json,
) -> dict[str, Any]:
    spec = ENGINE_SPECS[engine]
    body = dict(spec.get("extra_body") or {})
    body["prompt"] = prompt
    idem = "geo-" + hashlib.sha1(f"{engine}:{prompt}:{datetime.date.today().isoformat()}".encode("utf-8")).hexdigest()[:20]
    headers = {
        "Authorization": f"Bearer {api_key}",
        "X-Max-Price": str(spec["max_price"]),
        "Idempotency-Key": idem,
        "User-Agent": UA,
    }
    t0 = time.perf_counter()
    try:
        status, resp = http_fn(DX_BASE + spec["path"], method="POST", body=body, headers=headers, timeout=35)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:180]
        except Exception:
            pass
        return {
            "engine": engine,
            "label": spec["label"],
            "ok": False,
            "error": f"HTTP {e.code} {err_body}".strip(),
            "charged_usd": 0.0,
            "mention_hit": False,
            "citation_hit": False,
            "citations": [],
            "answer_excerpt": "",
            "elapsed_sec": round(time.perf_counter() - t0, 1),
        }
    except Exception as e:
        return {
            "engine": engine,
            "label": spec["label"],
            "ok": False,
            "error": str(e)[:180],
            "charged_usd": 0.0,
            "mention_hit": False,
            "citation_hit": False,
            "citations": [],
            "answer_excerpt": "",
            "elapsed_sec": round(time.perf_counter() - t0, 1),
        }

    job_data = resp.get("data") if isinstance(resp, dict) else {}
    job_id = str((job_data or {}).get("job_id") or "")
    charged = 0.0

    # Poll /v1/jobs/{id} (free!) until terminal status
    if job_id and (job_data or {}).get("status") not in ("completed", "partial", "failed"):
        deadline = time.time() + max(15, poll_timeout_sec)
        poll_headers = {"Authorization": f"Bearer {api_key}", "User-Agent": UA}
        while time.time() < deadline:
            retry_s = int((job_data or {}).get("retry_after_seconds") or 3)
            time.sleep(max(2, min(8, retry_s)))
            try:
                _, poll_resp = http_fn(f"{DX_BASE}/v1/jobs/{job_id}", method="GET", headers=poll_headers, timeout=25)
                job_data = poll_resp.get("data") if isinstance(poll_resp, dict) else job_data
            except Exception:
                continue
            if (job_data or {}).get("status") in ("completed", "partial", "failed"):
                break

    # Extract billed amount & guard against unfinished poll timeout (prevents false mention hits on input prompt!)
    try:
        charged = float((job_data or {}).get("charged") or 0.0)
    except (TypeError, ValueError):
        charged = 0.0

    final_job_status = str((job_data or {}).get("status") or "").lower()
    if job_id and final_job_status not in ("completed", "partial"):
        return {
            "engine": engine,
            "label": spec["label"],
            "ok": False,
            "job_id": job_id,
            "error": f"poll_timeout_or_incomplete: status={final_job_status or 'unknown'} (可稍后免费 GET /v1/jobs/{job_id} 取回)",
            "charged_usd": round(charged, 6),
            "mention_hit": False,
            "citation_hit": False,
            "citations": [],
            "answer_excerpt": "",
            "elapsed_sec": round(time.perf_counter() - t0, 1),
        }

    result_payload: Any = job_data
    items = (job_data or {}).get("items") or []
    if isinstance(items, list) and items:
        it0 = items[0] if isinstance(items[0], dict) else {}
        if it0.get("status") == "failed":
            return {
                "engine": engine,
                "label": spec["label"],
                "ok": False,
                "job_id": job_id,
                "error": f"job_failed: {it0.get('failure_reason') or it0.get('error') or 'unknown'}",
                "charged_usd": round(charged, 6),
                "mention_hit": False,
                "citation_hit": False,
                "citations": [],
                "answer_excerpt": "",
                "elapsed_sec": round(time.perf_counter() - t0, 1),
            }
        # Follow result URL or file URL if provided (free download)
        res_ref = it0.get("result") or ((it0.get("file") or {}).get("url") if isinstance(it0.get("file"), dict) else "")
        if isinstance(res_ref, str) and res_ref.startswith(("http://", "https://", "/")):
            full_res_url = res_ref if res_ref.startswith("http") else (DX_BASE + res_ref)
            try:
                dl_headers = {"Authorization": f"Bearer {api_key}", "User-Agent": UA} if full_res_url.startswith(DX_BASE) else {"User-Agent": UA}
                _, dl_json = http_fn(full_res_url, method="GET", headers=dl_headers, timeout=30)
                result_payload = dl_json
            except Exception as e:
                result_payload = {"raw_item": it0, "download_error": str(e)}
        elif it0.get("result"):
            result_payload = it0["result"]
        else:
            result_payload = it0

    answer_text, citations = _extract_urls_and_text(result_payload)
    low_ans = answer_text.lower()
    low_cites = " ".join(citations).lower()
    mention_hits = [t for t in brand_terms if t.lower() in low_ans]
    citation_hits = [d for d in domain_terms if d.lower() in low_cites or d.lower() in low_ans]

    return {
        "engine": engine,
        "label": spec["label"],
        "ok": True,
        "job_id": job_id,
        "charged_usd": round(charged, 6),
        "mention_hit": bool(mention_hits),
        "mention_hits": mention_hits,
        "citation_hit": bool(citation_hits),
        "citation_hits": citation_hits,
        "citations": citations[:10],
        "answer_excerpt": answer_text[:650],
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }


def _extract_volume_rows(payload: Any) -> list[dict[str, Any]]:
    """Normalize DataXAPI ai_search.keywords.volume.get response into sorted keyword rows."""
    raw_items: list[Any] = []
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            for k in ("items", "keywords", "results", "list"):
                if isinstance(data.get(k), list):
                    raw_items = data[k]
                    break
        if not raw_items:
            for k in ("items", "keywords", "results"):
                if isinstance(payload.get(k), list):
                    raw_items = payload[k]
                    break
    rows: list[dict[str, Any]] = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        kw = str(it.get("keyword") or it.get("term") or it.get("query") or "").strip()
        vol = it.get("monthly_volume")
        if vol is None:
            vol = it.get("volume", it.get("ai_search_volume", it.get("search_volume", 0)))
        try:
            vol_int = int(vol or 0)
        except (TypeError, ValueError):
            vol_int = 0
        history = it.get("monthly") or it.get("monthly_searches") or it.get("months") or it.get("history") or []
        if kw:
            rows.append({
                "keyword": kw,
                "monthly_volume": vol_int,
                "months_count": len(history) if isinstance(history, list) else 0,
                "raw": it,
            })
    rows.sort(key=lambda r: r["monthly_volume"], reverse=True)
    return rows


def run_prompt_volume(
    keywords: list[str],
    *,
    budget: float = DEFAULT_BUDGET,
    api_key: str | None = None,
    poll_timeout_sec: int = 60,
    http_fn=_http_json,
) -> dict[str, Any]:
    """Query US monthly AI assistant prompt volume via POST /v1/ai_search/keywords/volume/get."""
    key = (api_key if api_key is not None else os.environ.get("DATAXAPI_API_KEY", "")).strip()
    if not key:
        return {"ok": False, "error": "未检测到 DATAXAPI_API_KEY 环境变量"}

    clean_kws: list[str] = []
    seen: set[str] = set()
    for raw in keywords:
        w = str(raw or "").strip()
        if w and w not in seen:
            seen.add(w)
            clean_kws.append(w)
    if not clean_kws:
        return {"ok": False, "error": "keywords 列表为空"}

    limit = clamp_budget(budget)
    est_price = round(0.018 + 0.00018 * len(clean_kws), 5)
    if est_price > limit + 1e-9:
        return {"ok": False, "error": f"预估费用 ${est_price:.4f} 超过预算上限 ${limit:.3f}"}

    max_price = round(est_price + 0.005, 4)
    idem = "vol-" + hashlib.sha1((",".join(clean_kws) + ":" + datetime.date.today().isoformat()).encode("utf-8")).hexdigest()[:20]
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Max-Price": str(max_price),
        "Idempotency-Key": idem,
        "User-Agent": UA,
    }
    t0 = time.perf_counter()
    try:
        _, resp = http_fn(
            DX_BASE + "/v1/ai_search/keywords/volume/get",
            method="POST",
            body={"keywords": clean_kws},
            headers=headers,
            timeout=45,
        )
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return {"ok": False, "error": f"HTTP {e.code} {err_body}".strip(), "charged_usd": 0.0}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200], "charged_usd": 0.0}

    # Handle async 202 job OR sync 200 direct response
    payload: Any = resp
    charged = 0.0
    job_data = resp.get("data") if isinstance(resp, dict) else None
    if isinstance(job_data, dict) and job_data.get("job_id"):
        job_id = str(job_data["job_id"])
        if job_data.get("status") not in ("completed", "partial", "failed"):
            deadline = time.time() + max(15, poll_timeout_sec)
            poll_headers = {"Authorization": f"Bearer {key}", "User-Agent": UA}
            while time.time() < deadline:
                retry_s = int(job_data.get("retry_after_seconds") or 3)
                time.sleep(max(2, min(8, retry_s)))
                try:
                    _, poll_resp = http_fn(f"{DX_BASE}/v1/jobs/{job_id}", method="GET", headers=poll_headers, timeout=25)
                    job_data = poll_resp.get("data") if isinstance(poll_resp, dict) else job_data
                except Exception:
                    continue
                if (job_data or {}).get("status") in ("completed", "partial", "failed"):
                    break
        try:
            charged = float((job_data or {}).get("charged") or 0.0)
        except (TypeError, ValueError):
            charged = 0.0
        items = (job_data or {}).get("items") or []
        if isinstance(items, list) and items and isinstance(items[0], dict):
            it0 = items[0]
            res_ref = it0.get("result") or ((it0.get("file") or {}).get("url") if isinstance(it0.get("file"), dict) else "")
            if isinstance(res_ref, str) and res_ref.startswith(("http://", "https://", "/")):
                full_url = res_ref if res_ref.startswith("http") else (DX_BASE + res_ref)
                dl_hdr = {"Authorization": f"Bearer {key}", "User-Agent": UA} if full_url.startswith(DX_BASE) else {"User-Agent": UA}
                _, payload = http_fn(full_url, method="GET", headers=dl_hdr, timeout=30)
            elif it0.get("result"):
                payload = it0["result"]
            else:
                payload = it0
    elif isinstance(resp, dict):
        meta = resp.get("meta") if isinstance(resp.get("meta"), dict) else {}
        try:
            charged = float(meta.get("charged") or resp.get("charged") or est_price)
        except (TypeError, ValueError):
            charged = est_price

    rows = _extract_volume_rows(payload)
    return {
        "ok": True,
        "ran_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec="seconds"),
        "keyword_count": len(clean_kws),
        "est_usd": round(est_price, 5),
        "charged_usd": round(charged, 6),
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "rows": rows,
        "raw_preview": "" if rows else json.dumps(payload, ensure_ascii=False)[:600],
    }


def render_volume_markdown(vol: dict[str, Any]) -> str:
    if not vol.get("ok"):
        return f"AI 提问量查询失败：{vol.get('error', '未知错误')}"
    lines = [
        f"# AI 搜索月度提问量实测（{vol.get('ran_at', '')[:10]}）",
        "",
        f"- **查询词数**：{vol.get('keyword_count', 0)} 个 ｜ **实扣**：**${vol.get('charged_usd', 0):.5f}**（耗时 {vol.get('elapsed_sec', 0)}s）",
        "",
        "| 排名 | 关键词 | 月度 AI 提问量估算（US） | 历史月数 |",
        "| :---: | :--- | :---: | :---: |",
    ]
    for i, r in enumerate(vol.get("rows") or [], 1):
        lines.append(f"| {i} | `{r['keyword']}` | **{r['monthly_volume']:,}** | {r.get('months_count', 0)} |")
    if not vol.get("rows") and vol.get("raw_preview"):
        lines.append(f"\n> 原始返回预览：`{vol['raw_preview']}`")
    return "\n".join(lines) + "\n"


def run_geo_audit(
    *,
    preset: str = "all",
    include_branded: bool = False,
    custom_prompt: str = "",
    custom_engines: list[str] | None = None,
    custom_brands: list[str] | None = None,
    custom_domains: list[str] | None = None,
    budget: float = DEFAULT_BUDGET,
    api_key: str | None = None,
    http_fn=_http_json,
) -> dict[str, Any]:
    key = (api_key if api_key is not None else os.environ.get("DATAXAPI_API_KEY", "")).strip()
    if not key:
        return {"ok": False, "error": "未检测到 DATAXAPI_API_KEY 环境变量"}

    limit = clamp_budget(budget)
    cases: list[dict[str, Any]] = []
    if custom_prompt:
        cases.append({
            "case_id": "custom",
            "title": "自定义 GEO 体检词",
            "prompt": custom_prompt,
            "engines": [e for e in (custom_engines or ["chatgpt", "perplexity", "deepseek"]) if e in ENGINE_SPECS],
            "brand_terms": custom_brands or ["overseas_saas", "rag-serving-kit", "example-studio"],
            "domain_terms": custom_domains or ["example.com", "example.com"],
        })
    else:
        keys = ["overseas_saas", "rag"] if preset == "all" else ([preset] if preset in PRESET_SUITES else ["overseas_saas", "rag"])
        for k in keys:
            for c in PRESET_SUITES[k]:
                if (not include_branded) and c["case_id"].endswith("_brand"):
                    continue
                cases.append(c)

    # Plan calls strictly within budget before firing
    planned: list[tuple[dict[str, Any], str]] = []
    est_total = 0.0
    skipped: list[str] = []
    for c in cases:
        for eng in c["engines"]:
            est = float(ENGINE_SPECS[eng]["est_price"])
            if est_total + est > limit + 1e-9:
                skipped.append(f"{c['case_id']}:{eng} (预算上限 ${limit:.3f})")
                continue
            est_total = round(est_total + est, 6)
            planned.append((c, eng))

    results_by_case: dict[str, list[dict[str, Any]]] = {c["case_id"]: [] for c in cases}
    total_charged = 0.0

    if planned:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(planned))) as ex:
            futs = {
                ex.submit(
                    run_single_engine_check,
                    eng,
                    c["prompt"],
                    brand_terms=c["brand_terms"],
                    domain_terms=c["domain_terms"],
                    api_key=key,
                    http_fn=http_fn,
                ): (c["case_id"], eng)
                for c, eng in planned
            }
            for fut in concurrent.futures.as_completed(futs):
                cid, _ = futs[fut]
                res = fut.result()
                results_by_case[cid].append(res)
                total_charged = round(total_charged + float(res.get("charged_usd") or 0.0), 6)

    case_reports = []
    for c in cases:
        rows = results_by_case.get(c["case_id"]) or []
        ok_rows = [r for r in rows if r.get("ok")]
        case_reports.append({
            "case_id": c["case_id"],
            "title": c["title"],
            "prompt": c["prompt"],
            "engines_ok": len(ok_rows),
            "engines_total": len(rows),
            "mention_hits": sum(1 for r in ok_rows if r.get("mention_hit")),
            "citation_hits": sum(1 for r in ok_rows if r.get("citation_hit")),
            "results": rows,
        })

    return {
        "ok": True,
        "ran_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec="seconds"),
        "preset": preset,
        "budget_usd": limit,
        "est_usd": round(est_total, 4),
        "charged_usd": round(total_charged, 4),
        "skipped": skipped,
        "cases": case_reports,
    }


def render_markdown(audit: dict[str, Any]) -> str:
    if not audit.get("ok"):
        return f"GEO 体检失败：{audit.get('error', '未知错误')}"
    lines = [
        f"# 多引擎 AI 搜索 GEO 可见度实测体检报告（{audit.get('ran_at', '')[:10]}）",
        "",
        f"- **检测时间**：{audit.get('ran_at', '')}",
        f"- **预算与实耗**：实扣 **${audit.get('charged_usd', 0):.4f}**（预估 ${audit.get('est_usd', 0):.4f} / 上限 ${audit.get('budget_usd', 0):.2f}）",
    ]
    if audit.get("skipped"):
        lines.append(f"- **因预算上限跳过**：{'；'.join(audit['skipped'])}")

    for c in audit.get("cases") or []:
        lines.extend([
            "",
            f"## {c['title']}",
            f"- **测试问题**：`{c['prompt']}`",
            f"- **汇总**：成功 {c['engines_ok']}/{c['engines_total']} 引擎 ｜ 品牌提及 **{c['mention_hits']}** ｜ 域名引用 **{c['citation_hits']}**",
            "",
            "| AI 引擎 | 状态 | 品牌提及 | 域名引用 | 实扣(USD) | 耗时 | 引用来源数 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ])
        for r in c.get("results") or []:
            st = "OK" if r.get("ok") else f"ERR: {str(r.get('error') or '')[:32]}"
            mh = "命中" if r.get("mention_hit") else "未提及"
            ch = "命中" if r.get("citation_hit") else "未引用"
            lines.append(
                f"| {r['label']} | {st} | {mh} | {ch} | ${r.get('charged_usd', 0):.5f} | {r.get('elapsed_sec', 0)}s | {len(r.get('citations') or [])} |"
            )
        for r in c.get("results") or []:
            if not r.get("ok"):
                continue
            lines.append(f"\n### {r['label']} 回答摘录")
            lines.append(f"> {(r.get('answer_excerpt') or '').replace(chr(10), ' ')[:420]}")
            if r.get("citations"):
                lines.append("- 引用链接：" + " · ".join(r["citations"][:5]))
    return "\n".join(lines) + "\n"


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="多引擎 AI 搜索 GEO 可见度与提问量实测脚本（DataXAPI v2.0）")
    ap.add_argument("--preset", choices=("all", "overseas_saas", "rag"), default="all", help="预设测试套件")
    ap.add_argument("--include-branded", action="store_true", help="同时测试含品牌词的收录直查")
    ap.add_argument("--prompt", default="", help="自定义测试问题（覆盖 preset）")
    ap.add_argument("--engines", default="chatgpt,gemini,perplexity,deepseek,doubao", help="自定义模式引擎列表（支持 15 引擎）")
    ap.add_argument("--list-engines", action="store_true", help="列出全部支持引擎与单价")
    ap.add_argument("--volume", default="", help="逗号分隔的英文关键词列表，查询月度 AI 提问量")
    ap.add_argument("--volume-preset", choices=("", "all", "rag", "overseas_saas"), default="", help="使用内置 AI 提问量关键词组")
    ap.add_argument("--budget", type=float, default=DEFAULT_BUDGET, help=f"预算上限 USD（默认 {DEFAULT_BUDGET}，硬封顶 {HARD_BUDGET_CEILING}）")
    ap.add_argument("--format", choices=("md", "json"), default="md", help="输出格式")
    ap.add_argument("--out", default="", help="可选：写入报告文件")
    args = ap.parse_args()

    if args.list_engines:
        for k, v in ENGINE_SPECS.items():
            print(f"{k:20s} | {v.get('region',''):6s} | ${v['est_price']:.5f} | {v['label']} ({v['path']})")
        return 0

    if args.volume.strip() or args.volume_preset:
        kws = [x.strip() for x in args.volume.split(",") if x.strip()] if args.volume.strip() else (
            VOLUME_PRESETS["rag"] + VOLUME_PRESETS["overseas_saas"] if args.volume_preset == "all" else VOLUME_PRESETS[args.volume_preset]
        )
        vol = run_prompt_volume(kws, budget=args.budget)
        out_txt = json.dumps(vol, ensure_ascii=False, indent=2) if args.format == "json" else render_volume_markdown(vol)
        if args.out:
            try:
                p = Path(args.out)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(out_txt, encoding="utf-8", newline="\n")
            except OSError as e:
                print(f"[WARN] 写入报告文件失败: {e}", file=sys.stderr)
        print(out_txt)
        return 0 if vol.get("ok") else 1

    audit = run_geo_audit(
        preset=args.preset,
        include_branded=args.include_branded,
        custom_prompt=args.prompt.strip(),
        custom_engines=[e.strip() for e in args.engines.split(",") if e.strip()],
        budget=args.budget,
    )
    out_txt = json.dumps(audit, ensure_ascii=False, indent=2) if args.format == "json" else render_markdown(audit)
    if args.out:
        try:
            p = Path(args.out)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(out_txt, encoding="utf-8", newline="\n")
        except OSError as e:
            print(f"[WARN] 写入报告文件失败（内容已在下方完整输出）: {e}", file=sys.stderr)
    print(out_txt)
    return 0 if audit.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
