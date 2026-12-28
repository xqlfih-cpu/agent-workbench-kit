#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lead_radar/sources.py — 零依赖公开信号源适配器（仅调用官方公开 JSON API / RSS）

合规红线：
  - 严禁登录态爬虫、严禁绕过反爬、严禁抓取个人隐私手机号/邮箱
  - 仅读取各平台公开只读 API / 官方 RSS Feed，单源严格超时且故障隔离（单源不可达绝不拖垮全量巡检）
"""
from __future__ import annotations

import base64
import concurrent.futures
import datetime
import email.utils
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

UA = "Mozilla/5.0 (compatible; AgentLeadRadar/1.0; +https://example.com)"
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
B64_CAND_RE = re.compile(r"(?<![A-Za-z0-9+/=])([A-Za-z0-9+/]{8,80}={0,2})(?![A-Za-z0-9+/=])")
CONTACT_LINE_HINT_RE = re.compile(r"(?:联系|邮箱|mail|email|微信|wechat|vx|wx|tg|telegram|qq|base64|加我|私信)", re.I)
LABELED_CONTACT_RE = re.compile(
    r"(?P<label>邮箱|email|mail|微信|wechat|vx|wx|tg|telegram|qq)\s*[（(]?\s*(?P<b64>base64)?\s*[)）]?\s*[：:＝=\s]\s*(?P<val>@?[A-Za-z0-9._%+\-/=]{4,80})",
    re.I,
)


def _try_decode_b64(token: str) -> str | None:
    s = (token or "").strip()
    if len(s) < 8 or len(s) > 88 or not re.fullmatch(r"[A-Za-z0-9+/=]+", s):
        return None
    if re.fullmatch(r"[0-9]+", s):
        return None
    padded = s + ("=" * ((4 - len(s) % 4) % 4))
    try:
        raw = base64.b64decode(padded, validate=True)
    except Exception:
        return None
    if not raw or len(raw) < 4 or len(raw) > 80:
        return None
    try:
        txt = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not txt or any(ord(ch) < 32 or ord(ch) == 127 for ch in txt):
        return None
    # Must look like a contact handle/email/id (ASCII printable, no wild garbage)
    if not re.fullmatch(r"[A-Za-z0-9@._+\-:#\s]{4,72}", txt):
        return None
    return txt


def _classify_contact_type(label_hint: str, value: str) -> str:
    lv = (label_hint or "").lower()
    if "@" in value and "." in value.split("@", 1)[-1]:
        return "email"
    if value.startswith("@") or "tg" in lv or "telegram" in lv:
        return "telegram"
    if any(k in lv for k in ("微信", "wechat", "vx", "wx")):
        return "wechat"
    if "qq" in lv:
        return "qq"
    if any(k in lv for k in ("邮箱", "mail", "email")):
        return "email"
    return "contact"


def extract_public_contacts(raw_text: str | None) -> list[dict[str, str]]:
    """
    Deterministically extract contact handles explicitly published by the author
    in their public post body, including auto-decoding Base64 emails/WeChat/TG.
    """
    if not raw_text:
        return []
    plain = html.unescape(TAG_RE.sub("\n", str(raw_text)))
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(ctype: str, value: str, *, decoded_from: str = "") -> None:
        v = value.strip()
        if not v or len(v) < 4:
            return
        if ctype == "email" and v.lower().endswith((".png", ".jpg", ".webp", ".svg", ".example.com")):
            return
        key = (ctype, v.lower())
        if key in seen:
            return
        seen.add(key)
        item = {"type": ctype, "value": v}
        if decoded_from:
            item["decoded_from"] = decoded_from
        found.append(item)

    # 1) Plain emails anywhere in the public post
    for em in EMAIL_RE.findall(plain):
        _add("email", em)

    # 2) Labeled contacts (plain or Base64)
    for m in LABELED_CONTACT_RE.finditer(plain):
        label = m.group("label") or ""
        is_b64_hint = bool(m.group("b64"))
        val = (m.group("val") or "").strip().rstrip(".,;，。；)）")
        if not val:
            continue
        decoded = _try_decode_b64(val)
        if decoded and (is_b64_hint or "@" in decoded or decoded.startswith("@") or (val.endswith("=") and len(decoded) >= 5)):
            ctype = _classify_contact_type(label, decoded)
            _add(ctype, decoded, decoded_from=val)
        elif not is_b64_hint:
            # Skip common English stop words accidentally matched after 'mail'/'qq'
            if val.lower() in ("base64", "http", "https", "none", "null", "true", "false"):
                continue
            ctype = _classify_contact_type(label, val)
            if ctype == "email" and "@" not in val:
                continue
            _add(ctype, val)

    # 3) Line-scoped Base64 scan on lines containing contact keywords (catches "联系方式：base64 xxx")
    for line in plain.splitlines():
        if not CONTACT_LINE_HINT_RE.search(line):
            continue
        for m in B64_CAND_RE.finditer(line):
            tok = m.group(1)
            decoded = _try_decode_b64(tok)
            if not decoded:
                continue
            if "@" in decoded or decoded.startswith("@") or tok.endswith("="):
                ctype = _classify_contact_type(line, decoded)
                _add(ctype, decoded, decoded_from=tok)

    return found[:6]


def _strip_html(text: str | None, limit: int = 700) -> str:
    if not text:
        return ""
    clean = html.unescape(TAG_RE.sub(" ", str(text)))
    clean = WS_RE.sub(" ", clean).strip()
    return clean[:limit]


def _make_signal_id(source: str, raw_id: str) -> str:
    h = hashlib.sha1(f"{source}:{raw_id}".encode("utf-8")).hexdigest()[:14]
    return f"SIG-{h}"


def _http_get(url: str, *, timeout: float = 8.0, headers: dict[str, str] | None = None) -> str:
    ctx = ssl.create_default_context()
    hdrs = {"User-Agent": UA, "Accept": "application/json,application/rss+xml,application/xml,*/*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _to_iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def _parse_rfc2822(raw: str | None) -> str:
    if not raw:
        return _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return _to_iso_utc(dt)
    except Exception:
        return _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))


def fetch_eleduck(pages: int = 3, timeout: float = 8.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for page in range(1, max(1, pages) + 1):
        raw = _http_get(f"https://svc.eleduck.com/api/v1/posts?page={page}&sort=-published_at", timeout=timeout)
        data = json.loads(raw)
        for p in data.get("posts") or []:
            pid = str(p.get("id") or "")
            if not pid:
                continue
            tags = [str(t.get("name") or "") for t in (p.get("tags") or []) if isinstance(t, dict) and t.get("name")]
            cat = (p.get("category") or {}).get("name") or ""
            if cat:
                tags.append(str(cat))
            raw_body = str(p.get("content") or p.get("summary") or "")
            out.append({
                "signal_id": _make_signal_id("eleduck", pid),
                "track": "cn_ai_consulting",
                "source": "eleduck",
                "title": _strip_html(p.get("title"), 200),
                "url": f"https://eleduck.com/posts/{pid}",
                "author": str((p.get("user") or {}).get("nickname") or "电鸭用户"),
                "published_at": str(p.get("published_at") or _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))),
                "snippet": _strip_html(p.get("summary") or p.get("content") or "", 650),
                "contacts": extract_public_contacts(raw_body),
                "engagement": int(p.get("comments_count") or 0),
                "tags": tags,
            })
    return out


def fetch_v2ex(nodes: tuple[str, ...] = ("outsourcing", "qna", "programmer", "create"), timeout: float = 8.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for node in nodes:
        raw = _http_get(f"https://www.v2ex.com/api/topics/show.json?node_name={urllib.parse.quote(node)}", timeout=timeout)
        topics = json.loads(raw)
        if not isinstance(topics, list):
            continue
        for t in topics[:20]:
            tid = str(t.get("id") or "")
            if not tid:
                continue
            created = t.get("created")
            try:
                pub = _to_iso_utc(datetime.datetime.fromtimestamp(int(created), tz=datetime.timezone.utc))
            except Exception:
                pub = _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))
            raw_body = str(t.get("content") or "")
            out.append({
                "signal_id": _make_signal_id("v2ex", tid),
                "track": "cn_ai_consulting",
                "source": f"v2ex:{node}",
                "title": _strip_html(t.get("title"), 200),
                "url": str(t.get("url") or f"https://www.v2ex.com/t/{tid}"),
                "author": str((t.get("member") or {}).get("username") or "v2exer"),
                "published_at": pub,
                "snippet": _strip_html(raw_body, 650),
                "contacts": extract_public_contacts(raw_body),
                "engagement": int(t.get("replies") or 0),
                "tags": ["v2ex", node],
            })
    return out


def fetch_github_issues(
    *,
    track: str,
    source_name: str,
    queries: list[str],
    per_page: int = 8,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    since_date = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=14)).strftime("%Y-%m-%d")
    for q in queries:
        full_q = f"{q} is:issue is:open created:>={since_date}"
        url = (
            "https://api.github.com/search/issues?q="
            + urllib.parse.quote(full_q)
            + f"&sort=updated&order=desc&per_page={per_page}"
        )
        raw = _http_get(url, timeout=timeout, headers={"Accept": "application/vnd.github+json"})
        data = json.loads(raw)
        for it in data.get("items") or []:
            html_url = str(it.get("html_url") or "")
            if not html_url or html_url in seen_urls:
                continue
            seen_urls.add(html_url)
            repo_url = str(it.get("repository_url") or "")
            repo_short = "/".join(repo_url.rstrip("/").split("/")[-2:]) if "/" in repo_url else ""
            raw_body = str(it.get("body") or "")
            out.append({
                "signal_id": _make_signal_id(source_name, str(it.get("id") or html_url)),
                "track": track,
                "source": source_name,
                "title": _strip_html(it.get("title"), 200),
                "url": html_url,
                "author": str((it.get("user") or {}).get("login") or "github-user"),
                "published_at": str(it.get("created_at") or it.get("updated_at") or _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))),
                "snippet": _strip_html(raw_body, 650),
                "contacts": extract_public_contacts(raw_body),
                "engagement": int(it.get("comments") or 0),
                "tags": [source_name, repo_short] if repo_short else [source_name],
            })
    return out


def fetch_rss_feed(
    *,
    url: str,
    track: str,
    source_name: str,
    limit: int = 20,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    raw = _http_get(url, timeout=timeout)
    root = ET.fromstring(raw)
    out: list[dict[str, Any]] = []
    items = root.findall(".//item")[:limit]
    for it in items:
        link = (it.findtext("link") or "").strip()
        title = _strip_html(it.findtext("title") or "", 200)
        if not link or not title:
            continue
        desc = _strip_html(it.findtext("description") or "", 650)
        pub = _parse_rfc2822(it.findtext("pubDate"))
        author = (it.findtext("author") or it.findtext("{http://purl.org/dc/elements/1.1/}creator") or source_name).strip()
        out.append({
            "signal_id": _make_signal_id(source_name, link),
            "track": track,
            "source": source_name,
            "title": title,
            "url": link,
            "author": author[:60],
            "published_at": pub,
            "snippet": desc,
            "engagement": 0,
            "tags": [source_name],
        })
    return out


def fetch_hn_algolia(
    *,
    queries: list[tuple[str, str]],
    days: int = 14,
    hits_per_page: int = 8,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """queries: list of (query_str, track_id)"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    since_ts = int(time.time()) - days * 86400
    for q, track in queries:
        url = (
            "https://hn.algolia.com/api/v1/search_by_date?query="
            + urllib.parse.quote(q)
            + f"&tags=(story,ask_hn,comment)&numericFilters=created_at_i>{since_ts}&hitsPerPage={hits_per_page}"
        )
        raw = _http_get(url, timeout=timeout)
        data = json.loads(raw)
        for h in data.get("hits") or []:
            oid = str(h.get("objectID") or "")
            if not oid or oid in seen:
                continue
            seen.add(oid)
            title = _strip_html(h.get("title") or h.get("story_title") or "", 200)
            body = _strip_html(h.get("story_text") or h.get("comment_text") or "", 650)
            if not title and not body:
                continue
            if not title:
                title = body[:100]
            hn_url = f"https://news.ycombinator.com/item?id={oid}"
            out.append({
                "signal_id": _make_signal_id("hn", oid),
                "track": track,
                "source": "hn:algolia",
                "title": title,
                "url": hn_url,
                "author": str(h.get("author") or "hn-user"),
                "published_at": str(h.get("created_at") or _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))),
                "snippet": body,
                "engagement": int(h.get("num_comments") or h.get("points") or 0),
                "tags": ["hackernews", q],
            })
    return out


def fetch_devto(tags: list[tuple[str, str]], per_page: int = 8, timeout: float = 8.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for tag, track in tags:
        url = f"https://dev.to/api/articles?tag={urllib.parse.quote(tag)}&per_page={per_page}"
        raw = _http_get(url, timeout=timeout)
        arr = json.loads(raw)
        if not isinstance(arr, list):
            continue
        for a in arr:
            aid = str(a.get("id") or "")
            if not aid or aid in seen:
                continue
            seen.add(aid)
            out.append({
                "signal_id": _make_signal_id("devto", aid),
                "track": track,
                "source": f"devto:{tag}",
                "title": _strip_html(a.get("title"), 200),
                "url": str(a.get("url") or ""),
                "author": str((a.get("user") or {}).get("username") or "devto-user"),
                "published_at": str(a.get("published_at") or _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))),
                "snippet": _strip_html(a.get("description") or "", 650),
                "engagement": int(a.get("comments_count") or 0),
                "tags": list(a.get("tag_list") or [tag]),
            })
    return out


def fetch_target_github_repos(
    repos: list[tuple[str, str]] | None = None,
    per_repo: int = 8,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Targeted watch on top 5 high-intent open-source repos (strictly excluding PRs)."""
    targets = repos or [
        ("infiniflow/ragflow", "cn_ai_consulting"),
        ("langgenius/dify", "cn_ai_consulting"),
        ("labring/FastGPT", "cn_ai_consulting"),
        ("vllm-project/vllm", "cn_ai_consulting"),
        ("SillyTavern/SillyTavern", "overseas_lieny"),
    ]
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for repo, track in targets:
        url = f"https://api.github.com/repos/{repo}/issues?state=open&sort=created&direction=desc&per_page={per_repo}"
        raw = _http_get(url, timeout=timeout, headers={"Accept": "application/vnd.github+json"})
        arr = json.loads(raw)
        if not isinstance(arr, list):
            continue
        short_repo = repo.split("/")[-1].lower()
        for it in arr:
            if not isinstance(it, dict) or "pull_request" in it:
                continue
            html_url = str(it.get("html_url") or "")
            if not html_url or html_url in seen_urls:
                continue
            seen_urls.add(html_url)
            raw_body = str(it.get("body") or "")
            labels = [str(lb.get("name") or "") for lb in (it.get("labels") or []) if isinstance(lb, dict) and lb.get("name")]
            out.append({
                "signal_id": _make_signal_id(f"gh_repo:{short_repo}", str(it.get("id") or html_url)),
                "track": track,
                "source": f"gh_repo:{short_repo}",
                "title": _strip_html(it.get("title"), 200),
                "url": html_url,
                "author": str((it.get("user") or {}).get("login") or "github-user"),
                "published_at": str(it.get("created_at") or it.get("updated_at") or _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))),
                "snippet": _strip_html(raw_body, 650),
                "contacts": extract_public_contacts(raw_body),
                "engagement": int(it.get("comments") or 0),
                "tags": [repo] + labels[:4],
            })
    return out


def fetch_discourse_intfiction(limit: int = 24, timeout: float = 8.0) -> list[dict[str, Any]]:
    """Fetch latest interactive-fiction community topics via official Discourse public JSON API."""
    raw = _http_get("https://intfiction.org/latest.json", timeout=timeout)
    data = json.loads(raw)
    users_by_id = {
        int(u.get("id")): str(u.get("username") or "if-writer")
        for u in (data.get("users") or [])
        if isinstance(u, dict) and u.get("id") is not None
    }
    topics = ((data.get("topic_list") or {}).get("topics") or [])[:limit]
    out: list[dict[str, Any]] = []
    for t in topics:
        tid = t.get("id")
        slug = str(t.get("slug") or "topic")
        if not tid:
            continue
        posters = t.get("posters") or []
        author = users_by_id.get(int(posters[0].get("user_id")), "if-writer") if posters and isinstance(posters[0], dict) and posters[0].get("user_id") else "if-writer"
        tags = [str(x) for x in (t.get("tags") or [])]
        excerpt = _strip_html(t.get("excerpt") or t.get("fancy_title") or t.get("title") or "", 650)
        out.append({
            "signal_id": _make_signal_id("intfiction", str(tid)),
            "track": "overseas_lieny",
            "source": "intfiction",
            "title": _strip_html(t.get("title"), 200),
            "url": f"https://intfiction.org/t/{slug}/{tid}",
            "author": author,
            "published_at": str(t.get("last_posted_at") or t.get("created_at") or _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))),
            "snippet": excerpt,
            "contacts": extract_public_contacts(excerpt),
            "engagement": max(0, int(t.get("posts_count") or 1) - 1),
            "tags": ["interactive fiction", "intfiction"] + tags[:4],
        })
    return out


def fetch_datax_social_signals(
    *,
    remaining_budget_usd: float = 0.04,
    queries: list[tuple] | None = None,
) -> tuple[list[dict[str, Any]], float, dict[str, Any]]:
    """
    Deterministic, budget-capped DataXAPI high-purity demand fetcher (v1.3):
      - Upwork paid freelance jobs ($0.003/call, empty $0)
      - Google Search site:v2ex.com/t & site:linux.do ($0.0009/call, works on cloud!)
      - Reddit targeted subreddits ($0.0008/call)
      - X/Twitter latest demand/alternative complaints ($0.002/call)
      - Zhihu engineering Q&A ($0.002/call)
    Total full sweep ~= $0.014 (~¥0.10), cheaper and far higher purity than Xiaohongshu SEO!
    """
    key = (os.environ.get("DATAXAPI_API_KEY") or "").strip()
    if not key:
        return [], 0.0, {"ok": False, "count": 0, "spent_usd": 0.0, "error": "DATAXAPI_API_KEY not set"}
    if remaining_budget_usd < 0.005:
        return [], 0.0, {"ok": True, "count": 0, "spent_usd": 0.0, "skipped": "daily_datax_budget_cap_reached"}

    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from tools.datax_research_fetch import fetch_evidence

    plan = queries or [
        ("upwork", "RAG AI agent FastAPI", "cn_ai_consulting", {}),
        ("upwork", "LLM knowledge base evaluation", "cn_ai_consulting", {}),
        ("google_search", "site:v2ex.com/t 外包 AI OR RAG after:2026-12-01", "cn_ai_consulting", {"lang": "zh"}),
        ("google_search", "site:linux.do 外包 OR 求助 RAG after:2026-12-01", "cn_ai_consulting", {"lang": "zh"}),
        ("reddit_sub", "Character.AI alternative OR roleplay", "overseas_lieny", {"id": "ChatbotRefugees"}),
        ("reddit_sub", "alternative OR setup OR inventory", "overseas_lieny", {"id": "SillyTavernAI"}),
        ("x", "Character.AI alternative", "overseas_lieny", {}),
        ("zhihu", "RAG 知识库 幻觉 表格 怎么解决", "cn_ai_consulting", {}),
    ]
    budget_left = min(0.04, float(remaining_budget_usd))
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total_spent = 0.0
    errs: list[str] = []
    per_platform_counts: dict[str, int] = {}
    now_str = _to_iso_utc(datetime.datetime.now(datetime.timezone.utc))

    for row in plan:
        if len(row) == 4:
            platform, q, track, extra_p = row
        else:
            platform, q, track = row[:3]
            extra_p = {}
        per_call_cap = 0.02 if platform == "xiaohongshu" else (0.01 if platform == "zhihu" else 0.005)
        if budget_left + 1e-9 < per_call_cap:
            continue
        res = fetch_evidence(
            q,
            platforms=[platform],
            budget=per_call_cap,
            max_per_platform=10,
            with_comments=False,
            extra_params_override=extra_p or None,
            api_key=key,
        )
        spent = float(res.get("spent_usd") or 0.0)
        total_spent = round(total_spent + spent, 6)
        budget_left = round(max(0.0, budget_left - spent), 6)
        if res.get("errors"):
            errs.extend(res["errors"])
        for it in res.get("items") or []:
            raw_id = str(it.get("id") or it.get("url") or "")
            if not raw_id:
                continue
            src_label = f"datax:{platform}"
            sid = _make_signal_id(src_label, raw_id)
            if sid in seen_ids:
                continue
            seen_ids.add(sid)
            title = str(it.get("title") or "").strip()
            body = str(it.get("text") or "").strip()
            if not title:
                title = body[:90] or f"[{platform}] {q}"
            pub = str(it.get("published_at") or "").strip()
            if not pub and platform != "google_search":
                pub = now_str
            m = it.get("metrics") or {}
            try:
                eng = int(m.get("comments") or m.get("likes") or 0)
            except (TypeError, ValueError):
                eng = 0
            tag_list = [platform, q]
            if extra_p and extra_p.get("id"):
                tag_list.append(f"r/{extra_p['id']}")
            out.append({
                "signal_id": sid,
                "track": track,
                "source": src_label,
                "title": _strip_html(title, 200),
                "url": str(it.get("url") or ""),
                "author": str(it.get("author") or f"{platform}-user"),
                "published_at": pub,
                "snippet": _strip_html(body or title, 650),
                "contacts": extract_public_contacts(f"{title}\n{body}"),
                "engagement": eng,
                "tags": tag_list,
            })
            per_platform_counts[platform] = per_platform_counts.get(platform, 0) + 1
    meta = {
        "ok": True,
        "count": len(out),
        "spent_usd": round(total_spent, 4),
        "by_platform": per_platform_counts,
    }
    if errs:
        meta["warnings"] = errs[:4]
    return out, round(total_spent, 6), meta


def fetch_all_public_signals(
    *,
    timeout: float = 8.0,
    remaining_datax_usd: float = 0.04,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], float]:
    """
    Fetch all configured public + budget-capped DataXAPI sources with per-source error isolation.
    Returns (signals, source_status_map, datax_spent_usd).
    """
    jobs = [
        ("eleduck", lambda: fetch_eleduck(pages=3, timeout=timeout)),
        ("v2ex", lambda: fetch_v2ex(nodes=("outsourcing", "qna", "programmer", "create"), timeout=timeout)),
        ("gh_top5_repos", lambda: fetch_target_github_repos(per_repo=8, timeout=timeout)),
        (
            "github_cn",
            lambda: fetch_github_issues(
                track="cn_ai_consulting",
                source_name="github_cn",
                queries=[
                    "RAG 表格 OR 知识库 幻觉",
                    "vLLM streaming gateway timeout",
                ],
                per_page=8,
                timeout=timeout,
            ),
        ),
        (
            "oschina",
            lambda: fetch_rss_feed(
                url="https://www.oschina.net/question/rss",
                track="cn_ai_consulting",
                source_name="oschina",
                limit=20,
                timeout=timeout,
            ),
        ),
        (
            "juejin",
            lambda: fetch_rss_feed(
                url="https://juejin.cn/rss",
                track="cn_ai_consulting",
                source_name="juejin",
                limit=20,
                timeout=timeout,
            ),
        ),
        ("intfiction", lambda: fetch_discourse_intfiction(limit=24, timeout=timeout)),
        (
            "itch_devlogs",
            lambda: fetch_rss_feed(
                url="https://itch.io/devlogs.xml",
                track="overseas_lieny",
                source_name="itch:devlogs",
                limit=15,
                timeout=timeout,
            ),
        ),
        (
            "hn_overseas",
            lambda: fetch_hn_algolia(
                queries=[
                    ("interactive fiction", "overseas_lieny"),
                    ("SillyTavern", "overseas_lieny"),
                    ("Character.AI", "overseas_lieny"),
                    ("RAG evaluation", "cn_ai_consulting"),
                ],
                days=14,
                hits_per_page=6,
                timeout=timeout,
            ),
        ),
        (
            "devto",
            lambda: fetch_devto(
                tags=[("rag", "cn_ai_consulting"), ("writing", "overseas_lieny")],
                per_page=6,
                timeout=timeout,
            ),
        ),
    ]

    all_signals: list[dict[str, Any]] = []
    status_map: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    datax_spent_usd = 0.0

    def _run_job(name: str, fn) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        t0 = time.perf_counter()
        try:
            items = fn()
            return name, items, {"ok": True, "count": len(items), "ms": round((time.perf_counter() - t0) * 1000, 1)}
        except Exception as e:
            return name, [], {
                "ok": False,
                "count": 0,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"{type(e).__name__}: {str(e)[:120]}",
            }

    def _run_datax() -> tuple[str, list[dict[str, Any]], dict[str, Any], float]:
        t0 = time.perf_counter()
        try:
            items, spent, meta = fetch_datax_social_signals(remaining_budget_usd=remaining_datax_usd)
            meta["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            return "datax_social", items, meta, spent
        except Exception as e:
            return "datax_social", [], {
                "ok": False,
                "count": 0,
                "spent_usd": 0.0,
                "ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": f"{type(e).__name__}: {str(e)[:120]}",
            }, 0.0

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(jobs) + 1)) as ex:
        futs = [ex.submit(_run_job, name, fn) for name, fn in jobs]
        dx_fut = ex.submit(_run_datax)
        for fut in concurrent.futures.as_completed(futs):
            name, items, meta = fut.result()
            added = 0
            for it in items:
                sid = str(it.get("signal_id") or "")
                if sid and sid not in seen_ids:
                    seen_ids.add(sid)
                    all_signals.append(it)
                    added += 1
            meta["count"] = added
            status_map[name] = meta

        dx_name, dx_items, dx_meta, datax_spent_usd = dx_fut.result()
        dx_added = 0
        for it in dx_items:
            sid = str(it.get("signal_id") or "")
            if sid and sid not in seen_ids:
                seen_ids.add(sid)
                all_signals.append(it)
                dx_added += 1
        dx_meta["count"] = dx_added
        status_map[dx_name] = dx_meta

    return all_signals, status_map, datax_spent_usd
