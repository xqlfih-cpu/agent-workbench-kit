#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/datax_research_fetch.py — 确定性带预算硬锁的 DataXAPI 社媒一手证据采集器（v1.0）

严格遵守 role-secretary 铁律：
  1. 严禁由 LLM 循环直调 api.dataxapi.com；所有 DataXAPI 付费调用统一收口至此确定性脚本。
  2. 双层防烧钱熔断：
     - 请求头硬锁 X-Max-Price: 0.01
     - 命令行 --budget 默认 $0.04、硬上限封顶 $0.15（超额立刻停止发包）
  3. API Key 仅从环境变量 DATAXAPI_API_KEY 读取，绝不落盘、绝不打印。
  4. 零第三方依赖（纯 Python 3 标准库）。
"""
from __future__ import annotations
import argparse
import hashlib
import html as html_mod
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

DX_BASE = 'https://api.dataxapi.com'
DX_PRICE_CAP = 0.01
HARD_BUDGET_CEILING = 0.15
DEFAULT_BUDGET = 0.04
UA = 'WBResearchFetch/1.0'

PLATFORM_SPECS = {
    'upwork': {
        'label': 'Upwork',
        'search_path': '/v1/upwork/jobs/search',
        'comments_path': None,
        'extra_params': {'limit': 10},
        'max_price': 0.005,
        'url_tpl': 'https://www.upwork.com/jobs/{id}',
    },
    'reddit_sub': {
        'label': 'Reddit子版',
        'search_path': '/v1/reddit/subreddits/posts/search',
        'comments_path': None,
        'extra_params': {'sort': 'latest', 'limit': 10},
        'max_price': 0.005,
        'url_tpl': 'https://www.reddit.com/comments/{id}',
    },
    'x': {
        'label': 'X',
        'search_path': '/v1/x/posts/search',
        'comments_path': None,
        'extra_params': {'sort': 'latest', 'limit': 10},
        'max_price': 0.005,
        'url_tpl': 'https://x.com/i/web/status/{id}',
    },
    'google_search': {
        'label': 'Google',
        'search_path': '/v1/google_search/results/search',
        'comments_path': None,
        'extra_params': {'limit': 10},
        'max_price': 0.005,
        'url_tpl': '{id}',
    },
    'xiaohongshu': {
        'label': '小红书',
        'search_path': '/v1/xiaohongshu/notes/search',
        'comments_path': None,
        'extra_params': {'sort': 'latest', 'published_within': 'week'},
        'max_price': 0.02,
        'url_tpl': 'https://www.xiaohongshu.com/explore/{id}',
    },
    'zhihu': {
        'label': '知乎',
        'search_path': '/v1/zhihu/posts/search',
        'comments_path': None,
        'extra_params': {'sort': 'popular', 'type': 'answer'},
        'url_tpl': 'https://www.zhihu.com/question/{id}',
    },
    'reddit': {
        'label': 'Reddit',
        'search_path': '/v1/reddit/posts/search',
        'comments_path': '/v1/reddit/posts/comments/list',
        'comment_id_param': 'id',
        'extra_params': {'sort': 'relevance', 'published_within': 'year'},
        'url_tpl': 'https://www.reddit.com/comments/{id}',
    },
    'youtube': {
        'label': 'YouTube',
        'search_path': '/v1/youtube/videos/search',
        'comments_path': '/v1/youtube/videos/comments/list',
        'comment_id_param': 'video_id',
        'extra_params': {'sort': 'relevance'},
        'url_tpl': 'https://www.youtube.com/watch?v={id}',
    },
    'tiktok': {
        'label': 'TikTok',
        'search_path': '/v1/tiktok/videos/search',
        'comments_path': '/v1/tiktok/videos/comments/list',
        'comment_id_param': 'video_id',
        'extra_params': {},
        'url_tpl': 'https://www.tiktok.com/@{id}',
    },
    'threads': {
        'label': 'Threads',
        'search_path': '/v1/threads/posts/search',
        'comments_path': None,
        'extra_params': {},
        'url_tpl': 'https://www.threads.net/post/{id}',
    },
    'linkedin': {
        'label': 'LinkedIn',
        'search_path': '/v1/linkedin/posts/search',
        'comments_path': None,
        'extra_params': {},
        'url_tpl': 'https://www.linkedin.com/feed/update/{id}',
    },
}

_TAG_RE = re.compile(r'<[^>]+>')
_WS_RE = re.compile(r'\s+')


def clean_text(val, max_len=360) -> str:
    if val is None:
        return ''
    s = str(val)
    if '<' in s and '>' in s:
        s = _TAG_RE.sub(' ', s)
    s = html_mod.unescape(s)
    s = _WS_RE.sub(' ', s).strip()
    return s[:max_len]


def pick(obj, *paths, default=''):
    for p in paths:
        cur = obj
        ok = True
        for part in p.split('.'):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, '', []):
            return cur
    return default


def choose_platforms(query: str, platforms_arg: str) -> list[str]:
    raw = (platforms_arg or 'auto').strip().lower()
    if raw == 'auto':
        has_cjk = bool(re.search(r'[\u4e00-\u9fff]', query or ''))
        return ['zhihu', 'reddit', 'youtube'] if has_cjk else ['reddit', 'youtube', 'tiktok']
    out = []
    for p in raw.split(','):
        p = p.strip()
        if p in PLATFORM_SPECS and p not in out:
            out.append(p)
    return out or ['zhihu', 'reddit']


def clamp_budget(val: float) -> float:
    try:
        b = float(val)
    except (TypeError, ValueError):
        b = DEFAULT_BUDGET
    return max(0.005, min(HARD_BUDGET_CEILING, round(b, 4)))


def _http_get_json(url: str, params: dict, headers: dict, timeout: int = 35) -> dict:
    if params:
        qs = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, '')})
        full_url = f'{url}?{qs}' if qs else url
    else:
        full_url = url
    req = urllib.request.Request(full_url, headers=headers, method='GET')
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8', errors='replace'))


def _extract_items(data: dict) -> list:
    items = pick(
        data,
        'data.items', 'data.jobs', 'data.results', 'data.organic_results',
        'data.posts', 'data.comments', 'data.videos', 'data.item', 'data',
        default=[],
    )
    if isinstance(items, dict):
        inner = (
            items.get('items') or items.get('jobs') or items.get('results')
            or items.get('organic_results') or items.get('posts')
            or items.get('comments') or items.get('videos')
        )
        return inner if isinstance(inner, list) else [items]
    return items if isinstance(items, list) else []


def _normalize_item(platform: str, raw: dict) -> dict:
    spec = PLATFORM_SPECS[platform]
    item_id = str(pick(raw, 'id', 'job_id', 'video_id', 'post_id', 'answer_id', 'question_id', 'native_id', 'url', 'link', default='')).strip()
    title = clean_text(pick(raw, 'title', 'question.title', 'question_title', 'headline', 'name', default=''), 160)
    body = clean_text(pick(raw, 'text', 'description', 'content', 'excerpt', 'body', 'selftext', 'snippet', default=''), 480)
    # Enrich Upwork job snippet with explicit budget / hourly rate / skills if present
    if platform == 'upwork':
        extra_bits = []
        ctype = pick(raw, 'contract_type', 'type', default='')
        budget = pick(raw, 'budget.amount', 'budget', 'amount', 'fixed_budget', default='')
        rate_min = pick(raw, 'hourly_rate.min', 'hourly_budget.min', 'hourly_min', default='')
        rate_max = pick(raw, 'hourly_rate.max', 'hourly_budget.max', 'hourly_max', default='')
        skills = raw.get('skills') or []
        if ctype:
            extra_bits.append(f'type={ctype}')
        if budget not in ('', None, {}):
            extra_bits.append(f'budget={budget}')
        if rate_min or rate_max:
            extra_bits.append(f'hourly=${rate_min}-${rate_max}')
        if isinstance(skills, list) and skills:
            sk_str = ', '.join(str(s.get('name') if isinstance(s, dict) else s) for s in skills[:6])
            if sk_str:
                extra_bits.append(f'skills=[{sk_str}]')
        if extra_bits:
            body = clean_text(' | '.join(extra_bits) + ' — ' + body, 520)
    author = clean_text(pick(raw, 'author.username', 'author.name', 'author_name', 'author', 'client.country', 'channel.name', 'user.username', 'displayed_link', 'domain', default=''), 60)
    url = str(pick(raw, 'url', 'permalink', 'link', default='')).strip()
    if url.startswith('/'):
        if platform in ('reddit', 'reddit_sub'):
            url = 'https://www.reddit.com' + url
        elif platform == 'zhihu':
            url = 'https://www.zhihu.com' + url
        elif platform == 'upwork':
            url = 'https://www.upwork.com' + url
    if not url and item_id:
        url = spec['url_tpl'].format(id=item_id)
    published = str(pick(raw, 'published_at', 'created_at', 'created_time', 'posted_at', 'date', 'updated_at', default=''))[:19]
    likes = pick(raw, 'metrics.likes', 'metrics.upvotes', 'metrics.voteup_count', 'voteup_count', 'likes', 'score', default='')
    comments = pick(raw, 'metrics.comments', 'metrics.comment_count', 'comment_count', 'num_comments', default='')
    views = pick(raw, 'metrics.views', 'views', default='')
    return {
        'platform': platform,
        'platform_label': spec['label'],
        'id': item_id,
        'title': title,
        'text': body,
        'author': author,
        'published_at': published,
        'metrics': {'likes': likes, 'comments': comments, 'views': views},
        'url': url,
    }


def fetch_evidence(
    query: str,
    *,
    platforms: list[str] | None = None,
    budget: float = DEFAULT_BUDGET,
    max_per_platform: int = 8,
    with_comments: bool = False,
    extra_params_override: dict | None = None,
    api_key: str | None = None,
    http_get=_http_get_json,
) -> dict:
    clean_q = clean_text(query, 100)
    if not clean_q:
        return {'ok': False, 'error': '查询关键词不能为空', 'items': [], 'spent_usd': 0.0}

    key = (api_key if api_key is not None else os.environ.get('DATAXAPI_API_KEY', '')).strip()
    if not key:
        return {'ok': False, 'error': '未检测到 DATAXAPI_API_KEY 环境变量', 'items': [], 'spent_usd': 0.0}

    limit = clamp_budget(budget)
    chosen = platforms or choose_platforms(clean_q, 'auto')
    spent = 0.0
    balance_after = None
    calls = 0
    errors = []
    results = []

    def _call(path: str, params: dict, tag: str, price_cap: float = DX_PRICE_CAP):
        nonlocal spent, balance_after, calls
        if spent + price_cap > limit + 1e-9:
            errors.append(f'预算上限拦截（已花 ${spent:.4f} / 上限 ${limit:.4f}），跳过 {path}')
            return []
        idem = 'dx-' + hashlib.sha1(f'{tag}:{path}:{json.dumps(params, sort_keys=True, ensure_ascii=False)}'.encode('utf-8')).hexdigest()[:20]
        headers = {
            'Authorization': f'Bearer {key}',
            'X-Max-Price': str(price_cap),
            'Idempotency-Key': idem,
            'User-Agent': UA,
        }
        try:
            data = http_get(DX_BASE + path, params, headers, 35)
        except urllib.error.HTTPError as e:
            errors.append(f'{tag} HTTP {e.code}')
            return []
        except Exception as e:
            errors.append(f'{tag} 异常: {e}')
            return []

        calls += 1
        billing = pick(data, 'meta.billing', default={}) or {}
        try:
            amt = float(pick(billing, 'amount', 'cost', 'price', default=0) or 0)
        except (TypeError, ValueError):
            amt = 0.0
        if amt > 0:
            spent = round(spent + amt, 6)
        bal = pick(billing, 'balance_after', default=None)
        if bal not in (None, ''):
            try:
                balance_after = round(float(bal), 4)
            except (TypeError, ValueError):
                pass
        return _extract_items(data)

    for pf in chosen:
        spec = PLATFORM_SPECS.get(pf)
        if not spec:
            continue
        params = dict(spec.get('extra_params') or {})
        if extra_params_override:
            params.update(extra_params_override)
        params['query'] = clean_q
        pf_cap = float(spec.get('max_price') or DX_PRICE_CAP)
        raw_items = _call(spec['search_path'], params, f'{pf}.search', price_cap=pf_cap)
        normed = []
        for r in raw_items[:max_per_platform]:
            if isinstance(r, dict):
                normed.append(_normalize_item(pf, r))
        results.extend(normed)

        # 可选：为首条高相关帖子拉取真实评论（仍受同一 --budget 硬锁保护）
        if with_comments and spec.get('comments_path') and normed and normed[0].get('id'):
            c_param = {spec.get('comment_id_param', 'id'): normed[0]['id']}
            raw_cmts = _call(spec['comments_path'], c_param, f'{pf}.comments')
            for c in raw_cmts[:6]:
                if isinstance(c, dict):
                    nc = _normalize_item(pf, c)
                    nc['is_comment'] = True
                    nc['title'] = f"[评论] {normed[0]['title'] or normed[0]['id']}"
                    results.append(nc)

    return {
        'ok': True,
        'query': clean_q,
        'platforms': chosen,
        'budget_usd': limit,
        'spent_usd': round(spent, 4),
        'balance_after_usd': balance_after,
        'calls': calls,
        'count': len(results),
        'errors': errors,
        'items': results,
    }


def render_markdown(res: dict) -> str:
    if not res.get('ok'):
        return f"DataXAPI 采集未执行：{res.get('error', '未知错误')}"
    lines = [
        f"### DataXAPI 社媒一手证据（关键词：`{res['query']}`）",
        f"- 平台：{', '.join(res.get('platforms') or [])} ｜ 调用 {res.get('calls', 0)} 次 ｜ 实耗 **${res.get('spent_usd', 0):.4f}**（预算上限 ${res.get('budget_usd', 0):.2f}）"
        + (f" ｜ 账户余额 ${res['balance_after_usd']:.4f}" if res.get('balance_after_usd') is not None else ''),
        f"- 命中条数：{res.get('count', 0)} 条",
    ]
    if res.get('errors'):
        lines.append(f"- 提示/跳过：{'；'.join(res['errors'])}")
    lines.append('')
    for idx, it in enumerate(res.get('items') or [], 1):
        m = it.get('metrics') or {}
        m_parts = [f'{k}:{v}' for k, v in (('赞', m.get('likes')), ('评', m.get('comments')), ('看', m.get('views'))) if v not in ('', None)]
        m_str = f"（{' / '.join(m_parts)}）" if m_parts else ''
        head = it.get('title') or it.get('text', '')[:50] or it.get('id')
        lines.append(f"{idx}. **[{it['platform_label']}]** {head}{m_str}")
        if it.get('text') and it.get('text') != head:
            lines.append(f"   - 摘录：{it['text']}")
        meta = ' · '.join(x for x in (it.get('author'), it.get('published_at'), it.get('url')) if x)
        if meta:
            lines.append(f"   - 来源：{meta}")
    return '\n'.join(lines)


def main() -> int:
    if sys.stdout is not None:
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    ap = argparse.ArgumentParser(description='带 --budget 硬上限的 DataXAPI 社媒一手证据采集器')
    ap.add_argument('--query', required=True, help='短关键词（建议 2–6 个词，避免长句 0 命中）')
    ap.add_argument('--platforms', default='auto', help='auto 或逗号分隔: zhihu,reddit,youtube,tiktok,threads,linkedin')
    ap.add_argument('--budget', type=float, default=DEFAULT_BUDGET, help=f'本次最大预算 USD（默认 {DEFAULT_BUDGET}，硬封顶 {HARD_BUDGET_CEILING}）')
    ap.add_argument('--max-per-platform', type=int, default=6, help='每个平台最多返回条数')
    ap.add_argument('--with-comments', action='store_true', help='对热门首帖追加拉取评论（计入同一预算上限）')
    ap.add_argument('--format', choices=('md', 'json'), default='md', help='输出格式')
    args = ap.parse_args()

    res = fetch_evidence(
        args.query,
        platforms=choose_platforms(args.query, args.platforms),
        budget=args.budget,
        max_per_platform=max(1, min(20, args.max_per_platform)),
        with_comments=args.with_comments,
    )
    if args.format == 'json':
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(res))
    return 0 if res.get('ok') else 1


if __name__ == '__main__':
    raise SystemExit(main())
