#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Miaomory 同款：本地知识库全文关键词 + 稀缺度(IDF)打分检索工具 (kb_search.py v2.0)
供 秘书Agent / 决策脑Agent / 项目开发Agent / 子Agent 在不撑爆上下文的前提下精准定位知识库文档。

v2.0 升级（2026-12-25）：
  - 取消正文 4000 字截断，改为全量扫描整篇 Markdown 正文（100 篇约 68 万字，纯 Python 耗时 < 150ms）；
  - 新增命中段落摘录（snippet）与精确行号，Agent 可直接定位长文后半段而无需猜关键词；
  - 新增 --wiki-first / --category 过滤选项，默认对 07_主题Wiki 给予轻微综合优先权重。

用法：
  python kb_search.py "关键词1 关键词2 ..." [--agent 秘书Agent|决策脑Agent|开发Agent] [--category 07_主题Wiki] [--top 5] [--json]
  python kb_search.py --list-routing
"""
import os
import sys
import re
import math
import json
import argparse

if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

KB_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG_PATH = os.path.join(KB_ROOT, 'kb_catalog.json')
FORMAL_ROOT = os.path.join(KB_ROOT, '00_正式库')
VERSION = '2.0.0'


def tokenize(text):
    """支持中英文混合切词（英文单词 + 中文2字gram及空格分词）"""
    if not text:
        return []
    tokens = []
    for part in re.split(r'[\s,，。；;、/|｜:：()（）\[\]【】"\'<>《》\-_]+', text.lower()):
        if not part:
            continue
        tokens.append(part)
        if re.search(r'[\u4e00-\u9fff]', part) and len(part) > 2:
            for i in range(len(part) - 1):
                tokens.append(part[i:i + 2])
    return list(dict.fromkeys(tokens))


def load_catalog():
    if not os.path.exists(CATALOG_PATH):
        print("[!] 尚未生成 kb_catalog.json，请先运行 python tools/kb_gatekeeper.py rebuild")
        sys.exit(1)
    with open(CATALOG_PATH, 'r', encoding='utf-8') as f:
        return json.load(f)


def strip_frontmatter(text):
    return re.sub(r'^---\r?\n.*?\r?\n---\r?\n?', '', text, count=1, flags=re.S)


def extract_snippets(raw_text, terms, max_snippets=2):
    """从全文中提取最相关的命中行号与段落摘录（便于直接跳读长文后半段）"""
    if not raw_text or not terms:
        return []
    lines = raw_text.splitlines()
    hits = []
    in_fm = False
    for idx, line in enumerate(lines, 1):
        s = line.strip()
        if idx == 1 and s == '---':
            in_fm = True
            continue
        if in_fm:
            if s == '---':
                in_fm = False
            continue
        if not s or s.startswith('![') or s.startswith('---'):
            continue
        low = s.lower()
        cnt = sum(1 for t in terms if t in low)
        if cnt > 0:
            clean = re.sub(r'\s+', ' ', s)
            if len(clean) > 140:
                clean = clean[:137] + '...'
            hits.append((cnt, idx, clean))
    hits.sort(key=lambda x: (-x[0], x[1]))
    out = []
    seen_lines = set()
    for _cnt, ln, txt in hits:
        if any(abs(ln - sl) <= 2 for sl in seen_lines):
            continue
        seen_lines.add(ln)
        out.append({'line': ln, 'text': txt})
        if len(out) >= max_snippets:
            break
    return out


def search_kb(query_str, agent_filter=None, top_k=5, category_filter=None, wiki_first=False):
    catalog = load_catalog()
    docs = catalog.get('documents', [])
    if agent_filter:
        docs = [d for d in docs if agent_filter in d.get('target_agents', []) or '全员' in d.get('target_agents', [])]
    if category_filter:
        cf = category_filter.strip().lower()
        docs = [d for d in docs if cf in str(d.get('category', '') or '').lower()]

    raw_terms = [t.strip().lower() for t in re.split(r'[\s,，、/|]+', query_str) if t.strip()]
    query_tokens = tokenize(query_str)
    if not raw_terms and not query_tokens:
        return []

    N = max(len(docs), 1)
    all_terms = list(dict.fromkeys(raw_terms + query_tokens))
    df = {}
    doc_blobs = []
    for d in docs:
        title_str = str(d.get('title', '') or '').lower()
        kw_str = ' '.join(str(x) for x in (d.get('keywords') or [])).lower()
        raw_sum = d.get('summary', '')
        sum_str = (' '.join(str(x) for x in raw_sum) if isinstance(raw_sum, list) else str(raw_sum or '')).lower()
        cat_str = str(d.get('category', '') or '').lower()
        # v2.0：全文扫描整篇 Markdown 正文（不再截断前 4000 字）
        raw_full = ''
        body_str = ''
        md_abs = os.path.join(KB_ROOT, d.get('md_rel_path', ''))
        if os.path.isfile(md_abs):
            try:
                with open(md_abs, 'r', encoding='utf-8', errors='replace') as f:
                    raw_full = f.read()
                body_str = strip_frontmatter(raw_full).lower()
            except OSError:
                pass
        blob = f"{title_str}\n{kw_str}\n{sum_str}\n{cat_str}\n{body_str}"
        doc_blobs.append((d, title_str, kw_str, sum_str, body_str, raw_full))
        for t in all_terms:
            if t in blob:
                df[t] = df.get(t, 0) + 1

    scored = []
    for d, title_str, kw_str, sum_str, body_str, raw_full in doc_blobs:
        score = 0.0
        matched_raw = []
        for t in raw_terms:
            idf = math.log((N + 1.0) / (df.get(t, 0) + 0.5)) + 1.0
            hit = False
            if t in title_str:
                score += idf * 5.0
                hit = True
            if t in kw_str:
                score += idf * 4.0
                hit = True
            if t in sum_str:
                score += idf * 2.5
                hit = True
            if t in body_str:
                # 全文命中按词频对数增益（封顶防超长文刷分）
                tf = body_str.count(t)
                tf_gain = 1.0 + min(math.log1p(tf), 2.2) * 0.45
                score += idf * 1.15 * tf_gain
                hit = True
            if hit:
                matched_raw.append(t)

        for gt in query_tokens:
            if gt in raw_terms:
                continue
            idf = math.log((N + 1.0) / (df.get(gt, 0) + 0.5)) + 1.0
            if gt in title_str:
                score += idf * 1.2
            elif gt in kw_str:
                score += idf * 1.0
            elif gt in sum_str:
                score += idf * 0.6
            elif gt in body_str:
                score += idf * 0.35

        if len(matched_raw) > 1:
            overlap_bonus = 1.0 + 0.35 * (len(matched_raw) - 1)
            score *= overlap_bonus

        if d.get('category') == '07_主题Wiki' and score > 0:
            score *= (1.35 if wiki_first else 1.12)

        if score > 0:
            snippets = extract_snippets(raw_full, matched_raw or query_tokens[:4], max_snippets=2)
            scored.append((score, matched_raw, d, snippets))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]


def main():
    parser = argparse.ArgumentParser(description='本地知识库 Miaomory 全文稀缺度关键词检索工具 v2.0')
    parser.add_argument('query', nargs='?', default='', help='搜索关键词（多个词用空格分隔）')
    parser.add_argument('--agent', default=None, help='按适用 Agent 过滤（如 秘书Agent / 决策脑Agent / 开发Agent）')
    parser.add_argument('--category', default=None, help='按分类过滤（如 07_主题Wiki / 01_企业知识库系列）')
    parser.add_argument('--wiki-first', action='store_true', help='优先提升 07_主题Wiki 综合页排序权重')
    parser.add_argument('--top', type=int, default=5, help='返回条数（默认 5）')
    parser.add_argument('--json', action='store_true', help='输出 JSON 格式')
    parser.add_argument('--list-routing', action='store_true', help='输出 KB_INDEX.md 中的角色路由摘要')
    args = parser.parse_args()

    if args.list_routing:
        idx_path = os.path.join(KB_ROOT, 'KB_INDEX.md')
        if os.path.exists(idx_path):
            with open(idx_path, 'r', encoding='utf-8') as f:
                print(f.read())
        else:
            print("[!] 尚未生成 KB_INDEX.md，请先运行 python tools/kb_gatekeeper.py rebuild")
            sys.exit(1)
        return

    if not args.query.strip():
        parser.print_help()
        return

    results = search_kb(args.query, args.agent, args.top, args.category, args.wiki_first)
    if args.json:
        out = [{
            'score': round(sc, 2),
            'matched': m,
            'kb_id': d['kb_id'],
            'title': d['title'],
            'category': d['category'],
            'target_agents': d['target_agents'],
            'summary': d['summary'],
            'snippets': snips,
            'md_path': os.path.join(KB_ROOT, d['md_rel_path']),
            'html_path': os.path.join(KB_ROOT, d['html_rel_path']) if d.get('html_rel_path') else None,
        } for sc, m, d, snips in results]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    print(f"=== 知识库全文检索 v{VERSION}：\"{args.query}\"（命中前 {len(results)} 篇）===")
    if not results:
        print("未命中相关文档，请尝试更换同义词或查看 KB_INDEX.md。")
        return
    for idx, (sc, matched, d, snips) in enumerate(results, 1):
        md_abs = os.path.join(KB_ROOT, d['md_rel_path'])
        html_abs = os.path.join(KB_ROOT, d['html_rel_path']) if d.get('html_rel_path') else '无'
        print(f"\n[{idx}] {d['kb_id']} | {d['title']}  (稀缺度得分: {sc:.1f}, 命中词: {','.join(matched)})")
        print(f"    分类: {d['category']} | 适用角色: {', '.join(d.get('target_agents', []))}")
        print(f"    核心结论: {d.get('summary', '')}")
        for sp in snips:
            print(f"    命中摘录(L{sp['line']}): {sp['text']}")
        print(f"    AI读取(.md): {md_abs}")
        print(f"    本地预览(.html): {html_abs}")


if __name__ == '__main__':
    main()
