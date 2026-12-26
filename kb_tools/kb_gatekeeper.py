#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kb_gatekeeper.py — 本地知识库唯一写入口径（门禁 + 索引 + 审计，v1.3）

命令：
  rebuild                  扫描 00_正式库，重建 kb_catalog.json / KB_INDEX.md / index.html
                           已有 Frontmatter kb_id 永久保留，绝不重排；仅给无 ID 文档递增分配
  submit-new <路径>        敏感信息正则硬拦截 + 文件名安全检查，通过后移入 01_待审新增_决策脑审
  approve-new <文件名>     决策脑批准新增：分配不可变 kb_id、写入 Frontmatter、移入正式库、
                           登记 processed_submissions.json、重建索引
  reject-new <文件名>      驳回新增：登记 processed_submissions.json 并移入 _archived
  propose-edit <原文件> <新文件> <理由>
                           敏感信息预检 + 生成 Diff，进入 02_待批修改_人工审批
  approve-edit <申请ID>    强制交互式 TTY 人工确认（拒绝非交互/纯参数绕过），
                           覆盖原文件、保留旧版快照、联动重渲染同源 HTML、登记账本与审计
  approve-edit-batch [--all | ID...]
                           强制交互式 TTY 人工确认，一次短语批量核销多条待批修改
  apply-approval <回执JSON>
                           核销单份远程审批回执（方案 A: agent-primary / 方案 C: web-workbench），
                           校验 channel 白名单、防重放、敏感词复检与可选 Diff 哈希
  apply-approvals          批量扫描 _dispatch/approvals/{agent-primary,web-workbench}/APP-*.json 并核销
  rollback-edit <申请ID>   从 _archived/<ID>_旧版快照 一键无损还原旧版并重渲染 HTML + 重建索引
  lock-formal              为正式库文件设置 Windows 只读属性（防误写）
  unlock-formal            解除正式库只读（仅限维护操作前）
  audit                    体检：缺失配对、HTML 过期、重复指纹、kb_id 唯一性、待审/待批滞留等

设计原则（对应系统说明 V1.1 §6 + 远程审批协议 v1.3）：
  - .md 是唯一正文真相源；.html 由 .md 同源渲染
  - 门禁不做语义审批，只做硬约束拦截与可复现的文件操作
  - 覆盖旧文仅允许两条通道：本机真实 TTY 确认，或云端/工作台单向签发的审批回执
  - 所有覆盖均永久留存旧版快照并支持 rollback-edit 一键回滚
  - 所有 JSON 写入 = 同目录 .tmp + 原子替换
"""
import os
import sys
import re
import json
import time
import shutil
import stat
import hashlib
import argparse
import datetime
import difflib
from contextlib import contextmanager

sys.stdout.reconfigure(encoding='utf-8')

KB_ROOT = os.environ.get('KB_ROOT_OVERRIDE') or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DISPATCH_ROOT = os.environ.get('DISPATCH_ROOT_OVERRIDE') or os.path.join(os.path.dirname(KB_ROOT), '_dispatch')
FORMAL = os.path.join(KB_ROOT, '00_正式库')
STAGING = os.path.join(KB_ROOT, '01_待审新增_决策脑审')
PENDING = os.path.join(KB_ROOT, '02_待批修改_人工审批')
TOOLS = os.path.join(KB_ROOT, 'tools')
CATALOG = os.path.join(KB_ROOT, 'kb_catalog.json')
INDEX_MD = os.path.join(KB_ROOT, 'KB_INDEX.md')
PORTAL = os.path.join(KB_ROOT, 'index.html')
PROCESSED = os.path.join(KB_ROOT, 'processed_submissions.json')
AUDIT_LOG = os.path.join(KB_ROOT, 'kb_audit.jsonl')
SENSITIVE_LOCAL = os.path.join(TOOLS, 'sensitive_patterns.local.txt')
APPROVALS_DIR = os.path.join(DISPATCH_ROOT, 'approvals')
APPROVALS_PROCESSED = os.path.join(APPROVALS_DIR, '_processed')
ALLOWED_APPROVAL_CHANNELS = ('agent-primary', 'web-workbench')
APPROVAL_ID_RE = re.compile(r'^APP-[0-9A-Za-z_-]{6,64}$')
EDIT_ID_RE = re.compile(r'^EDIT-[0-9A-Za-z_-]{6,64}$')

TODAY = datetime.date.today().isoformat()

def is_real_tty():
    """Git Bash/管道重定向下 isatty() 可能误判，Windows 上用 GetConsoleMode 二次确认真实控制台"""
    if not sys.stdin.isatty():
        return False
    if os.name == 'nt':
        try:
            import ctypes
            import msvcrt
            mode = ctypes.c_uint32()
            return bool(ctypes.windll.kernel32.GetConsoleMode(
                msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
        except Exception:
            return False
    return True

# ---------------- 敏感信息正则硬拦截 ----------------
BUILTIN_PATTERNS = [
    r'AQ\.[A-Za-z0-9_\-]{10,}',                    # Google API key 前缀
    r'AIza[0-9A-Za-z_\-]{20,}',                    # Google API key
    r'sk-[A-Za-z0-9_\-]{16,}',                     # OpenAI 风格密钥
    r'ghp_[A-Za-z0-9]{20,}',                       # GitHub PAT
    r'-----BEGIN [A-Z ]*PRIVATE KEY-----',         # 私钥头
    r'(?im)^\s*Cookie\s*:',                        # Cookie 头
    r'(?im)^\s*Set-Cookie\s*:',                    # Set-Cookie 头
]
DANGEROUS_FILENAME_CHARS = re.compile(r'[$`"\'|<>]')

def load_sensitive_patterns():
    pats = list(BUILTIN_PATTERNS)
    if os.path.isfile(SENSITIVE_LOCAL):
        with open(SENSITIVE_LOCAL, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    pats.append(line)
    return [re.compile(p) for p in pats]

def sensitive_scan(path):
    """命中返回 [(行号, 片段)]，未命中返回 []"""
    hits = []
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except OSError as e:
        return [(-1, f'读取失败: {e}')]
    pats = load_sensitive_patterns()
    for i, line in enumerate(lines, 1):
        for p in pats:
            m = p.search(line)
            if m:
                hits.append((i, m.group(0)[:40]))
    return hits

def check_filename_safe(name):
    if DANGEROUS_FILENAME_CHARS.search(name):
        return f'文件名含危险 shell 字符: {name}'
    return None

# ---------------- Frontmatter 读写（无第三方依赖） ----------------
FM_RE = re.compile(r'^---\r?\n(.*?)\r?\n---\r?\n', re.S)

def parse_frontmatter(text):
    m = FM_RE.match(text)
    if not m:
        return {}, text
    meta, body = {}, text[m.end():]
    cur_key = None
    for line in m.group(1).splitlines():
        lm = re.match(r'^([A-Za-z_]+):\s*(.*)$', line)
        if lm:
            cur_key = lm.group(1)
            val = lm.group(2).strip().strip('"')
            if val.startswith('['):
                meta[cur_key] = [x.strip().strip('"') for x in val.strip('[]').split(',') if x.strip()]
            elif val == '':
                meta[cur_key] = [] if cur_key in ('keywords', 'target_agents') else ''
            else:
                meta[cur_key] = val
        elif cur_key in ('keywords', 'target_agents') and line.strip().startswith('- '):
            if not isinstance(meta.get(cur_key), list):
                meta[cur_key] = []
            meta[cur_key].append(line.strip()[2:].strip().strip('"'))
    return meta, body

def dump_frontmatter(meta):
    lines = ['---']
    for k, v in meta.items():
        if isinstance(v, list):
            lines.append(f'{k}:')
            for item in v:
                s = re.sub(r'\s+', ' ', str(item)).strip().replace('"', "'")
                lines.append(f'  - "{s}"')
        else:
            s = re.sub(r'\s+', ' ', str(v)).strip().replace('"', "'")
            lines.append(f'{k}: "{s}"')
    lines.append('---')
    return '\n'.join(lines) + '\n'

def content_hash(body):
    """剥离 Frontmatter / 时间戳 / 审批状态行，统一换行后计算"""
    t = body.replace('\r\n', '\n')
    t = re.sub(r'(?im)^.*(updated_at|审批状态|生成时间)\s*[:：].*$', '', t)
    t = re.sub(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?', '', t)
    return hashlib.sha256(t.strip().encode('utf-8')).hexdigest()[:16]

# ---------------- 元数据提取 ----------------
PLATFORM_RULES = [
    ('bilibili.com', 'bilibili'), ('b23.tv', 'bilibili'),
    ('mp.weixin.qq.com', 'wechat'), ('zhihu.com', 'zhihu'),
    ('xiaohongshu.com', 'xiaohongshu'), ('xhslink.com', 'xiaohongshu'),
]
AGENT_BY_CATEGORY = {
    '01_企业知识库系列': ['决策脑Agent', 'RAG子Agent'],
    '02_AI·Agent与VibeCoding': ['决策脑Agent', '开发Agent', '秘书Agent'],
    '03_产品与需求验证': ['秘书Agent', '决策脑Agent'],
    '04_专利与研发资料': ['决策脑Agent', '专利研发Agent'],
    '05_培训与外链': ['全员'],
    '06_项目沉淀与可复用Spec': ['决策脑Agent', '开发Agent'],
    '07_主题Wiki': ['全员'],
    '_root': ['全员'],
}
STOP_TOKENS = set('的 了 和 与 及 或 在 是 有 为 对 从 到 一个 我们 如何 什么 怎么 the and for with from this that'.split())

def extract_meta(md_path, rel_path, category):
    with open(md_path, 'r', encoding='utf-8', errors='replace') as f:
        text = f.read()
    meta, body = parse_frontmatter(text)
    h1 = re.findall(r'^#\s+(.+)$', body, re.M)
    title = meta.get('title') or (h1[0].strip() if h1 else os.path.splitext(os.path.basename(md_path))[0])
    urls = re.findall(r'https?://[^\s\)\]>"]+', text[:2500])
    source_url = meta.get('source_url') or (urls[0] if urls else '')
    platform = meta.get('platform') or ''
    if not platform and source_url:
        for frag, plat in PLATFORM_RULES:
            if frag in source_url:
                platform = plat
                break
    if not platform:
        platform = 'local'
    # 关键词：标题切词 + 二级标题高频词，最多 8 个
    kw = list(meta.get('keywords') or [])
    if not kw:
        heads = re.findall(r'^#{1,2}\s+(.+)$', body, re.M)[:10]
        cand = {}
        for h in [title] + heads:
            for tk in re.split(r'[\s,，。；;、/|｜:：()（）\[\]【】"\'<>《》\-_]+', h.lower()):
                if len(tk) >= 2 and tk not in STOP_TOKENS:
                    cand[tk] = cand.get(tk, 0) + 1
        kw = [k for k, _ in sorted(cand.items(), key=lambda x: -x[1])[:8]]
    summary = meta.get('summary') or ''
    if isinstance(summary, list):
        summary = ' '.join(str(x) for x in summary)
    summary = re.sub(r'\s+', ' ', str(summary)).strip()
    if not summary:
        m_one = re.search(r'^>\s*\*\*一句话结论\*\*[：:]\s*(.+)$', body, re.M)
        if m_one:
            summary = re.sub(r'\s+', ' ', m_one.group(1)).strip()
        else:
            paras = [re.sub(r'\s+', ' ', p).strip() for p in re.split(r'\n\s*\n', body)
                     if p.strip() and not p.strip().startswith(('#', '|', '>', '-', '*', '```'))]
            summary = paras[0] if paras else '待确认'
        if len(summary) > 120:
            summary = summary[:120] + '…'
    agents = list(meta.get('target_agents') or AGENT_BY_CATEGORY.get(category, ['全员']))
    html_rel = os.path.splitext(rel_path)[0] + '.html'
    html_abs = os.path.join(FORMAL, html_rel)
    return {
        'kb_id': meta.get('kb_id') or '',
        'title': title,
        'category': category,
        'md_rel_path': f'00_正式库/{rel_path}'.replace(os.sep, '/'),
        'html_rel_path': f'00_正式库/{html_rel}'.replace(os.sep, '/') if os.path.isfile(html_abs) else '',
        'source_url': source_url,
        'platform': platform,
        'keywords': kw,
        'target_agents': agents,
        'summary': summary,
        'content_hash': content_hash(body),
        'status': meta.get('status') or 'APPROVED',
        'updated_at': meta.get('updated_at') or TODAY,
        '_has_fm': bool(meta),
        '_meta': meta,
    }

# ---------------- 通用工具 ----------------
def atomic_write_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def audit(op, detail, src='', dst='', result='OK'):
    rec = {
        'ts': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'op': op, 'actor': 'kb_gatekeeper', 'src': src, 'dst': dst,
        'result': result, 'detail': detail,
    }
    with open(AUDIT_LOG, 'a', encoding='utf-8', newline='\n') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')

def load_processed():
    if os.path.isfile(PROCESSED):
        with open(PROCESSED, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {'schema_version': 1, 'items': {}}

def register_processed(sub_id, action, target=''):
    data = load_processed()
    data['items'][sub_id] = {
        'action': action, 'target': target,
        'processed_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
    }
    atomic_write_json(PROCESSED, data)

def scan_formal():
    docs = []
    for root, _dirs, files in os.walk(FORMAL):
        for fn in sorted(files):
            if not fn.endswith('.md'):
                continue
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, FORMAL)
            parts = rel.split(os.sep)
            category = parts[0] if len(parts) > 1 else '_root'
            docs.append((p, rel.replace(os.sep, '/'), category))
    return docs

# ---------------- HTML 同源渲染 ----------------
PORTAL_CSS = """
:root{--background:#f7f8fa;--foreground:#1f2937;--muted:#6b7280;--card:#ffffff;--border:#dfe3e8;--accent:#0f766e;--accent-soft:#e6f4f1;--code:#f0f2f5}
*{box-sizing:border-box}body{margin:0;background:var(--background);color:var(--foreground);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.75;font-size:16px}
main{max-width:1120px;margin:0 auto;padding:32px 24px 64px}article{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:40px 48px;box-shadow:0 4px 18px rgba(31,41,55,.04)}
h1{font-size:28px;line-height:1.35;margin:0 0 24px;padding-bottom:16px;border-bottom:2px solid var(--accent)}h2{font-size:22px;margin-top:36px;padding-top:8px;border-top:1px solid var(--border)}h3{font-size:18px;margin-top:26px}
p{margin:12px 0}a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
table{border-collapse:collapse;width:100%;margin:16px 0 24px;font-size:14px;display:block;overflow-x:auto}th,td{border:1px solid var(--border);padding:10px 12px;text-align:left;vertical-align:top}th{background:var(--code);font-weight:600}tr:nth-child(even) td{background:var(--background)}
code{font-family:Consolas,monospace;background:var(--code);padding:2px 5px;border-radius:4px;font-size:.9em;word-break:break-all}pre{background:var(--code);border:1px solid var(--border);border-radius:8px;padding:16px;overflow:auto}pre code{background:transparent;padding:0;font-size:13px}
ul,ol{padding-left:24px}li{margin:6px 0}blockquote{margin:16px 0;padding:12px 20px;border-left:4px solid var(--accent);background:var(--accent-soft)}
.muted{color:var(--muted);font-size:13px}.tag{display:inline-block;background:var(--accent-soft);color:var(--accent);border-radius:4px;padding:1px 8px;font-size:12px;margin-right:4px}
img{max-width:100%;max-height:560px;height:auto;border-radius:8px;border:1px solid var(--border);display:block;margin:10px 0}
@media(max-width:720px){main{padding:16px 12px}article{padding:24px 20px}h1{font-size:24px}}
@media print{body{background:var(--card)}article{border:0;box-shadow:none;padding:0}main{max-width:none;padding:0}}
"""

def _md_inline_fallback(raw):
    import html as _h
    s = _h.escape(raw, quote=True)
    # Inline code (protect before bold/link)
    code_slots = []
    def _save_code(m):
        code_slots.append(f'<code>{m.group(1)}</code>')
        return f'\x00CODE{len(code_slots)-1}\x00'
    s = re.sub(r'`([^`]+)`', _save_code, s)
    s = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(r'!\[([^\]]*)\]\(([^)]+)\)', r'<img src="\2" alt="\1" loading="lazy" />', s)
    s = re.sub(r'\[([^\]]+)\]\((https?://[^)]+)\)', r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>', s)
    for i, repl in enumerate(code_slots):
        s = s.replace(f'\x00CODE{i}\x00', repl)
    return s


def _render_markdown_fallback(md_text):
    """零外部依赖 Markdown -> HTML 渲染器（支持标题/表格/代码块/引用/列表/图片/链接）"""
    import html as _h
    lines = str(md_text or '').replace('\r\n', '\n').split('\n')
    out = []
    in_code = False
    code_buf = []
    in_ul = False
    in_ol = False
    in_tbl = False
    tbl_rows = []
    in_bq = False
    bq_buf = []

    def flush_lists():
        nonlocal in_ul, in_ol
        if in_ul:
            out.append('</ul>'); in_ul = False
        if in_ol:
            out.append('</ol>'); in_ol = False

    def flush_bq():
        nonlocal in_bq, bq_buf
        if in_bq:
            out.append('<blockquote>' + ''.join(f'<p>{_md_inline_fallback(x)}</p>' for x in bq_buf) + '</blockquote>')
            in_bq = False; bq_buf = []

    def flush_tbl():
        nonlocal in_tbl, tbl_rows
        if not in_tbl:
            return
        valid = [r for r in tbl_rows if not re.fullmatch(r'\|?[\s:-]+(?:\|[\s:-]+)+\|?', r.strip())]
        if valid:
            def split_cells(row):
                s = row.strip()
                if s.startswith('|'): s = s[1:]
                if s.endswith('|'): s = s[:-1]
                return [_md_inline_fallback(c.strip()) for c in re.split(r'(?<!\\)\|', s)]
            head = split_cells(valid[0])
            h = '<table><thead><tr>' + ''.join(f'<th>{c}</th>' for c in head) + '</tr></thead><tbody>'
            for r in valid[1:]:
                h += '<tr>' + ''.join(f'<td>{c}</td>' for c in split_cells(r)) + '</tr>'
            h += '</tbody></table>'
            out.append(h)
        in_tbl = False; tbl_rows = []

    for ln in lines:
        st = ln.strip()
        if st.startswith('```'):
            flush_lists(); flush_tbl(); flush_bq()
            if not in_code:
                in_code = True; code_buf = []
            else:
                out.append('<pre><code>' + _h.escape('\n'.join(code_buf)) + '</code></pre>')
                in_code = False; code_buf = []
            continue
        if in_code:
            code_buf.append(ln); continue
        if st.startswith('|') and st.endswith('|') and st.count('|') >= 2:
            flush_lists(); flush_bq()
            in_tbl = True; tbl_rows.append(ln); continue
        flush_tbl()
        if st.startswith('>'):
            flush_lists()
            in_bq = True; bq_buf.append(st[1:].strip()); continue
        flush_bq()
        if not st:
            flush_lists(); continue
        if re.fullmatch(r'-{3,}|\*{3,}', st):
            flush_lists(); out.append('<hr />'); continue
        hm = re.match(r'^(#{1,4})\s+(.+)$', st)
        if hm:
            flush_lists()
            lvl = len(hm.group(1))
            out.append(f'<h{lvl}>{_md_inline_fallback(hm.group(2))}</h{lvl}>')
            continue
        ulm = re.match(r'^[-*+]\s+(.+)$', st)
        if ulm:
            if in_ol: out.append('</ol>'); in_ol = False
            if not in_ul: out.append('<ul>'); in_ul = True
            out.append(f'<li>{_md_inline_fallback(ulm.group(1))}</li>')
            continue
        olm = re.match(r'^\d+\.\s+(.+)$', st)
        if olm:
            if in_ul: out.append('</ul>'); in_ul = False
            if not in_ol: out.append('<ol>'); in_ol = True
            out.append(f'<li>{_md_inline_fallback(olm.group(1))}</li>')
            continue
        flush_lists()
        out.append(f'<p>{_md_inline_fallback(st)}</p>')

    flush_lists(); flush_tbl(); flush_bq()
    if in_code:
        out.append('<pre><code>' + _h.escape('\n'.join(code_buf)) + '</code></pre>')
    return '\n'.join(out)


def render_html_for(md_abs, title=''):
    """由正式库 .md 同源渲染 .html；优先 markdown 库，缺失时无缝走内置零依赖渲染器"""
    with open(md_abs, 'r', encoding='utf-8', errors='replace') as f:
        text = f.read()
    meta, body = parse_frontmatter(text)
    title = title or meta.get('title') or os.path.splitext(os.path.basename(md_abs))[0]
    body_clean = re.sub(r'^\s*#\s+[^\r\n]+\r?\n?', '', body, count=1)
    try:
        import markdown
        body_html = markdown.markdown(body_clean, extensions=['tables', 'fenced_code', 'toc', 'sane_lists'])
    except ImportError:
        body_html = _render_markdown_fallback(body_clean)
    head = f'<h1>{title}</h1><p class="muted">kb_id: {meta.get("kb_id", "待分配")} ｜ 生成: {TODAY} ｜ 状态: {meta.get("status", "")}</p>'
    doc = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{title}</title><style>{PORTAL_CSS}</style></head>'
           f'<body><main><article>{head}{body_html}</article></main></body></html>')
    html_abs = os.path.splitext(md_abs)[0] + '.html'
    if os.path.isfile(html_abs):
        os.chmod(html_abs, stat.S_IWRITE)
    with open(html_abs, 'w', encoding='utf-8', newline='\n') as f:
        f.write(doc)
    return html_abs

# ---------------- rebuild ----------------
ROUTING_TABLE = """## 角色路由（何时必读哪类文档）

| 角色/任务 | 必读知识（先 `kb_search.py` 定位，再按需 `Read` 单篇 .md） |
|---|---|
| 秘书调研新想法 | 03_产品与需求验证：五道闸门 / 需求验证；02 中「找需求的3种方式」「Vibe Coding 如何找到真实需求」 |
| 决策脑写 PRD / 审查 DEMO | 02 中「5分钟学会写架构设计」「Code Review重构」「从ReAct到异步子Agent」「AI个人助理记忆设计」 |
| 开发项目 / 长期迭代 / 重构 | 02 中「项目越写越乱先改目录结构」「长期迭代如何避免越改越乱」；06_项目沉淀与可复用Spec |
| 前端 / 小程序子 Agent | 02 中「AI-UI设计方法-可复用手册」「全站风格统一」「小程序开发全流程踩坑总结」 |
| RAG / 专利知识库 | 01_企业知识库系列（数据集 / Embedding / 切片 / BM25 / 术语集 / Ontology）；04_专利与研发资料 |
| 跨篇主题复盘 / 快速掌握某领域共识 | **07_主题Wiki**（LLM Wiki 主题综合页，先读综合页再按 `kb_id` 追溯单篇原文） |
"""

def cmd_rebuild(_args):
    docs_raw = scan_formal()
    # 自动补齐缺失或过期的同源 .html（含 07_主题Wiki 与抽帧更新后的图文笔记）
    rendered_html = 0
    for p, _rel, _cat in docs_raw:
        html_p = os.path.splitext(p)[0] + '.html'
        if (not os.path.isfile(html_p)) or (os.path.getmtime(html_p) + 1.0 < os.path.getmtime(p)):
            if render_html_for(p):
                rendered_html += 1
    if rendered_html:
        print(f'[OK] 自动同步渲染 {rendered_html} 份同源 .html（补齐缺失/更新过期）')
    catalog_docs = []
    used_ids = {}
    # 第一遍：收集已有 kb_id
    for p, rel, cat in docs_raw:
        d = extract_meta(p, rel, cat)
        if d['kb_id']:
            used_ids[d['kb_id']] = rel
        catalog_docs.append([d, p])
    # 第二遍：无 ID 文档按分类递增分配，并回写 Frontmatter
    counters = {}
    for kid in used_ids:
        m = re.match(r'KB-(\d+)-(\d+)', kid)
        if m:
            counters[m.group(1)] = max(counters.get(m.group(1), 0), int(m.group(2)))
    assigned = 0
    for d, p in catalog_docs:
        if d['kb_id']:
            continue
        catnum_m = re.match(r'(\d+)_', d['category'])
        catnum = catnum_m.group(1) if catnum_m else '00'
        counters[catnum] = counters.get(catnum, 0) + 1
        d['kb_id'] = f'KB-{catnum}-{counters[catnum]:03d}'
        with open(p, 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
        meta, body = parse_frontmatter(text)
        meta.update({k: d[k] for k in ('kb_id', 'title', 'category', 'source_url', 'platform',
                                       'keywords', 'target_agents', 'summary', 'status', 'updated_at')})
        if os.path.isfile(p):
            os.chmod(p, stat.S_IWRITE)
        orig_mtime = os.path.getmtime(p)
        with open(p, 'w', encoding='utf-8', newline='\n') as f:
            f.write(dump_frontmatter(meta) + body.lstrip('\n'))
        # 仅注入 Frontmatter 不改变正文：恢复原 mtime，避免 audit 误报已有 HTML 全部过期
        html_pair = os.path.splitext(p)[0] + '.html'
        if os.path.isfile(html_pair):
            os.utime(p, (os.path.getatime(p), min(orig_mtime, os.path.getmtime(html_pair))))
        d['_has_fm'] = True
        assigned += 1
    for d, _p in catalog_docs:
        d.pop('_meta', None)
    catalog = {
        'schema_version': 1,
        'rebuilt_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'doc_count': len(catalog_docs),
        'documents': [d for d, _p in catalog_docs],
    }
    atomic_write_json(CATALOG, catalog)

    # KB_INDEX.md
    lines = ['# KB_INDEX.md — 本地知识库总路由', '',
             f'> 重建时间：{catalog["rebuilt_at"]} ｜ 正式库文档：{len(catalog_docs)} 篇', '',
             '> 使用纪律：Agent 不读全文，先查本表或运行 `python tools/kb_search.py "关键词"` 定位单篇。', '',
             ROUTING_TABLE, '', '## 全量文档目录', '']
    by_cat = {}
    for d, _p in catalog_docs:
        by_cat.setdefault(d['category'], []).append(d)
    for cat in sorted(by_cat):
        lines.append(f'### {cat}（{len(by_cat[cat])} 篇）')
        lines.append('')
        for d in sorted(by_cat[cat], key=lambda x: x['kb_id']):
            lines.append(f'- `{d["kb_id"]}` **{d["title"]}** — {d["summary"][:60]}')
        lines.append('')
    with open(INDEX_MD, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines))

    # index.html 门户（href 做 URL 编码，保证中文/·字符在 file:// 下可跳转）
    from urllib.parse import quote
    def enc(rel):
        return '/'.join(quote(seg) for seg in rel.split('/'))
    rows = []
    for cat in sorted(by_cat):
        rows.append(f'<h2>{cat}（{len(by_cat[cat])} 篇）</h2><table><tr><th>kb_id</th><th>标题</th><th>核心结论</th><th>平台</th><th>打开</th></tr>')
        for d in sorted(by_cat[cat], key=lambda x: x['kb_id']):
            html_link = f'<a href="{enc(d["html_rel_path"])}">HTML</a>' if d['html_rel_path'] else '<span class="muted">无</span>'
            rows.append(f'<tr><td><code>{d["kb_id"]}</code></td><td>{d["title"]}</td>'
                        f'<td>{d["summary"][:60]}</td><td>{d["platform"]}</td>'
                        f'<td>{html_link} ｜ <a href="{enc(d["md_rel_path"])}">MD</a></td></tr>')
        rows.append('</table>')
    portal_doc = ('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
                  '<meta name="viewport" content="width=device-width,initial-scale=1">'
                  f'<title>本地知识库总门户</title><style>{PORTAL_CSS}</style></head><body><main><article>'
                  f'<h1>本地知识库总门户</h1><p class="muted">重建时间：{catalog["rebuilt_at"]} ｜ 正式库 {len(catalog_docs)} 篇 ｜ '
                  '检索入口：<code>python tools/kb_search.py "关键词"</code></p>'
                  '<p class="muted">提示：请通过双击真实文件 <code><WORKSPACE_ROOT>\\KnowledgeBase\\index.html</code> 使用本门户'
                  '（WorkBuddy 预览面板只复制单个页面，相对链接在面板内不可用）。</p>'
                  + '\n'.join(rows) + '</article></main></body></html>')
    with open(PORTAL, 'w', encoding='utf-8', newline='\n') as f:
        f.write(portal_doc)

    audit('rebuild', f'文档 {len(catalog_docs)} 篇，新分配 kb_id {assigned} 个')
    print(f'[OK] rebuild 完成：{len(catalog_docs)} 篇文档，新分配 kb_id {assigned} 个，已有 ID 零漂移')
    print(f'     产物: kb_catalog.json / KB_INDEX.md / index.html')

# ---------------- submit / approve ----------------
def cmd_submit_new(args):
    src = args.path
    if not os.path.isfile(src):
        print(f'[!] 文件不存在: {src}'); sys.exit(1)
    name = os.path.basename(src)
    err = check_filename_safe(name)
    if err:
        print(f'[!] {err}'); sys.exit(2)
    hits = sensitive_scan(src)
    if hits:
        print(f'[拦截] 敏感信息硬拦截命中 {len(hits)} 处：')
        for ln, frag in hits[:10]:
            print(f'  行 {ln}: {frag}')
        audit('submit-new', f'敏感信息拦截 {len(hits)} 处', src=src, result='BLOCKED')
        sys.exit(3)
    # 忽略大小写的重名冲突
    for area in (FORMAL, STAGING):
        for root, _d, files in os.walk(area):
            for fn in files:
                if fn.lower() == name.lower() and os.path.join(root, fn) != src:
                    print(f'[!] 重名冲突（忽略大小写）: {os.path.join(root, fn)}'); sys.exit(4)
    os.makedirs(STAGING, exist_ok=True)
    dst = os.path.join(STAGING, name)
    shutil.copy2(src, dst)
    audit('submit-new', f'提交待审新增: {name}', src=src, dst=dst)
    print(f'[OK] 已提交至待审新增: {dst}（等待决策脑 approve-new）')

def cmd_approve_new(args):
    name = args.submission
    src = os.path.join(STAGING, name)
    if not os.path.isfile(src):
        print(f'[!] 待审区无此文件: {name}'); sys.exit(1)
    hits = sensitive_scan(src)
    if hits:
        print(f'[拦截] 审批前复检命中敏感信息 {len(hits)} 处，拒绝入库'); sys.exit(3)
    category = args.category or '06_项目沉淀与可复用Spec'
    cat_dir = os.path.join(FORMAL, category)
    os.makedirs(cat_dir, exist_ok=True)
    dst = os.path.join(cat_dir, name)
    shutil.move(src, dst)
    d = extract_meta(dst, f'{category}/{name}', category)
    # 分配不可变 kb_id
    existing = [x for x in scan_formal() if x[2] == category]
    nums = []
    for p2, _rel, _c in existing:
        meta2, _b = parse_frontmatter(open(p2, encoding='utf-8', errors='replace').read())
        m = re.match(r'KB-(\d+)-(\d+)', meta2.get('kb_id', ''))
        if m:
            nums.append(int(m.group(2)))
    catnum_m = re.match(r'(\d+)_', category)
    catnum = catnum_m.group(1) if catnum_m else '00'
    new_id = f'KB-{catnum}-{(max(nums) if nums else 0) + 1:03d}'
    meta, body = parse_frontmatter(open(dst, encoding='utf-8', errors='replace').read())
    meta.update({'kb_id': new_id, 'title': d['title'], 'category': category,
                 'source_url': d['source_url'], 'platform': d['platform'],
                 'keywords': d['keywords'], 'target_agents': d['target_agents'],
                 'summary': d['summary'], 'status': 'APPROVED', 'updated_at': TODAY})
    with open(dst, 'w', encoding='utf-8', newline='\n') as f:
        f.write(dump_frontmatter(meta) + body.lstrip('\n'))
    if not d['html_rel_path']:
        render_html_for(dst, d['title'])
    register_processed(name, 'approve-new', dst)
    audit('approve-new', f'{name} -> {new_id}', dst=dst)
    print(f'[OK] 已入库: {new_id} -> {dst}')
    cmd_rebuild(None)

def cmd_reject_new(args):
    name = args.submission
    src = os.path.join(STAGING, name)
    if not os.path.isfile(src):
        print(f'[!] 待审区无此文件: {name}'); sys.exit(1)
    arch = os.path.join(STAGING, '_archived')
    os.makedirs(arch, exist_ok=True)
    shutil.move(src, os.path.join(arch, name))
    register_processed(name, 'reject-new')
    audit('reject-new', name, src=src)
    print(f'[OK] 已驳回并归档: {name}')

def _bytes_sha256(data):
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _compute_unified_diff_bytes(old_bytes, new_bytes):
    old_lines = old_bytes.decode('utf-8', errors='replace').splitlines(keepends=True)
    new_lines = new_bytes.decode('utf-8', errors='replace').splitlines(keepends=True)
    diff_str = ''.join(difflib.unified_diff(old_lines, new_lines, fromfile='原文件', tofile='修改稿'))
    return diff_str.replace('\r\n', '\n').encode('utf-8')


@contextmanager
def _document_lock(orig_abs, timeout_sec=10.0, stale_sec=120.0):
    lock_dir = os.path.join(PENDING, '.locks')
    os.makedirs(lock_dir, exist_ok=True)
    key = hashlib.sha256(os.path.normcase(orig_abs).encode('utf-8')).hexdigest()[:16]
    lock_path = os.path.join(lock_dir, f'{key}.lock')
    deadline = time.monotonic() + timeout_sec
    fd = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f'{os.getpid()}|{time.time():.3f}|{orig_abs}\n'.encode('utf-8'))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                st = os.stat(lock_path)
                if time.time() - st.st_mtime > stale_sec:
                    os.unlink(lock_path)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f'等待文档锁超时: {orig_abs}')
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def cmd_propose_edit(args):
    orig, newf, reason = args.original, args.newfile, args.reason
    if not os.path.isfile(orig) or not os.path.isfile(newf):
        print('[!] 原文件或新文件不存在'); sys.exit(1)
    hits = sensitive_scan(newf)
    if hits:
        print(f'[拦截] 修改稿命中敏感信息 {len(hits)} 处'); sys.exit(3)
    os.makedirs(PENDING, exist_ok=True)
    base_id = 'EDIT-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    prop_id = base_id
    seq = 2
    while os.path.exists(os.path.join(PENDING, prop_id)):
        prop_id = f'{base_id}-{seq:02d}'
        seq += 1
    prop_dir = os.path.join(PENDING, prop_id)
    os.makedirs(prop_dir)
    staged_newf = os.path.join(prop_dir, os.path.basename(orig))
    shutil.copy2(newf, staged_newf)
    with open(orig, 'rb') as f:
        old_bytes = f.read()
    with open(staged_newf, 'rb') as f:
        new_bytes = f.read()
    orig_sha = _bytes_sha256(old_bytes)
    new_sha = _bytes_sha256(new_bytes)
    diff_bytes = _compute_unified_diff_bytes(old_bytes, new_bytes)
    diff_path = os.path.join(prop_dir, 'change.diff')
    with open(diff_path, 'wb') as f:
        f.write(diff_bytes)
    diff_sha = _bytes_sha256(diff_bytes)
    atomic_write_json(os.path.join(prop_dir, 'proposal.json'), {
        'proposal_id': prop_id, 'original': orig, 'reason': reason,
        'original_sha256': orig_sha,
        'newfile_sha256': new_sha,
        'diff_sha256': diff_sha,
        'created_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'status': 'WAIT_USER_APPROVAL',
    })
    audit('propose-edit', f'{prop_id}: {reason}', src=orig, dst=prop_dir)
    print(f'[OK] 修改申请已创建: {prop_id}\n     Diff: {diff_path}\n     Diff SHA256: {diff_sha[:16]}')
    print(f'     原稿 SHA256: {orig_sha[:16]} | 新稿 SHA256: {new_sha[:16]}')
    print('     需管理员通过本机终端 approve-edit 或远程审批回执确认生效')


def _sha_matches(actual_sha, expected_sha):
    exp = str(expected_sha or '').strip().lower()
    if len(exp) < 12:
        return False
    return actual_sha.lower().startswith(exp)


def _execute_edit_approve(prop_id, source_desc, expected_diff_sha='',
                          expected_original_sha='', expected_newfile_sha=''):
    """执行单条修改生效：文档锁内校验原稿+新稿+重算Diff完整性 + 敏感词复检 + 备份旧版快照 + 原子覆盖 + 联动重渲染 + 归档"""
    if not EDIT_ID_RE.match(prop_id):
        return False, f'非法申请 ID: {prop_id}'
    prop_dir = os.path.join(PENDING, prop_id)
    pj = os.path.join(prop_dir, 'proposal.json')
    if not os.path.isfile(pj):
        return False, f'待批修改不存在: {prop_id}'
    with open(pj, encoding='utf-8') as f:
        prop = json.load(f)
    orig = prop.get('original', '')
    if not orig:
        return False, f'proposal.json 缺少 original 字段: {prop_id}'
    # 防止 proposal.json 被篡改指向正式库外路径
    orig_abs = os.path.abspath(orig)
    formal_abs = os.path.abspath(FORMAL)
    if not (orig_abs == formal_abs or orig_abs.startswith(formal_abs + os.sep)):
        audit('approve-edit', f'{prop_id} 目标路径越界被拒绝: {orig_abs}', result='BLOCKED')
        return False, f'目标文件不在正式库目录内: {orig}'
    newf = os.path.join(prop_dir, os.path.basename(orig))
    if not os.path.isfile(newf):
        return False, f'修改稿文件缺失: {newf}'

    try:
        lock_ctx = _document_lock(orig_abs)
    except Exception as e:
        return False, f'获取文档锁失败: {e}'

    with lock_ctx:
        if not os.path.isfile(orig):
            audit('approve-edit', f'{prop_id} 目标原稿已不存在: {orig}', dst=orig, result='BLOCKED')
            return False, f'目标原稿不存在，已保留待批项请重新审阅: {prop_id}'
        hits = sensitive_scan(newf)
        if hits:
            audit('approve-edit', f'{prop_id} 生效前敏感词复检命中 {len(hits)} 处', dst=orig, result='BLOCKED')
            return False, f'敏感词复检命中 {len(hits)} 处: {prop_id}'

        with open(orig, 'rb') as f:
            cur_orig_bytes = f.read()
        with open(newf, 'rb') as f:
            cur_new_bytes = f.read()
        cur_orig_sha = _bytes_sha256(cur_orig_bytes)
        cur_new_sha = _bytes_sha256(cur_new_bytes)
        recomputed_diff_sha = _bytes_sha256(_compute_unified_diff_bytes(cur_orig_bytes, cur_new_bytes))

        prop_orig_sha = str(prop.get('original_sha256') or '').strip().lower()
        prop_new_sha = str(prop.get('newfile_sha256') or '').strip().lower()
        prop_diff_sha = str(prop.get('diff_sha256') or '').strip().lower()

        if prop_orig_sha and cur_orig_sha != prop_orig_sha:
            audit('approve-edit',
                  f'{prop_id} 原稿版本漂移被拒绝（提案 {prop_orig_sha[:16]} != 当前 {cur_orig_sha[:16]}）',
                  dst=orig, result='BLOCKED')
            return False, f'正式库原稿已变动（可能存在并行提案已生效），已保留待批项，请重新审阅: {prop_id}'

        if expected_original_sha and not _sha_matches(cur_orig_sha, expected_original_sha):
            audit('approve-edit', f'{prop_id} 审批回执原稿哈希不匹配', dst=orig, result='BLOCKED')
            return False, f'审批原稿哈希校验失败，已保留待批项: {prop_id}'

        if prop_new_sha and cur_new_sha != prop_new_sha:
            audit('approve-edit',
                  f'{prop_id} 待批修改稿内容与提案绑定摘要不一致（提案 {prop_new_sha[:16]} != 实际 {cur_new_sha[:16]}）',
                  dst=orig, result='BLOCKED')
            return False, f'待批修改稿已变动，与审阅版本不一致，已保留待批项请重新审阅: {prop_id}'

        if expected_newfile_sha and not _sha_matches(cur_new_sha, expected_newfile_sha):
            audit('approve-edit', f'{prop_id} 审批回执新稿哈希不匹配', dst=orig, result='BLOCKED')
            return False, f'审批新稿哈希校验失败，已保留待批项: {prop_id}'

        diff_path = os.path.join(prop_dir, 'change.diff')
        if not os.path.isfile(diff_path):
            audit('approve-edit', f'{prop_id} 缺少 change.diff 拒绝生效', dst=orig, result='BLOCKED')
            return False, f'缺少 change.diff 无法核验一致性，已保留待批项: {prop_id}'
        disk_diff_sha = _file_sha256(diff_path)

        # 无论是否旧版提案（无 original_sha256/newfile_sha256），均强制校验重算 Diff 与落盘 Diff 及提案摘要一致
        if prop_diff_sha and (disk_diff_sha != prop_diff_sha or recomputed_diff_sha != prop_diff_sha):
            audit('approve-edit',
                  f'{prop_id} 实时重算 Diff 摘要不一致（提案 {prop_diff_sha[:16]} 落盘 {disk_diff_sha[:16]} 实时 {recomputed_diff_sha[:16]}）',
                  dst=orig, result='BLOCKED')
            return False, f'当前原稿或待批稿与审阅差异不一致，已保留待批项请重新审阅: {prop_id}'
        if not prop_diff_sha and disk_diff_sha != recomputed_diff_sha:
            audit('approve-edit', f'{prop_id} 实时重算 Diff 与 change.diff 不一致', dst=orig, result='BLOCKED')
            return False, f'实时重算 Diff 与 change.diff 不一致，已保留待批项请重新审阅: {prop_id}'
        if expected_diff_sha:
            if not _sha_matches(disk_diff_sha, expected_diff_sha) or not _sha_matches(recomputed_diff_sha, expected_diff_sha):
                audit('approve-edit',
                      f'{prop_id} Diff 哈希不匹配（期望 {str(expected_diff_sha)[:16]} 落盘 {disk_diff_sha[:16]} 实时 {recomputed_diff_sha[:16]}）',
                      dst=orig, result='BLOCKED')
                return False, f'Diff 哈希校验失败（内容与审阅稿不一致），已保留待批项: {prop_id}'

        snap_dir = os.path.join(PENDING, '_archived', prop_id + '_旧版快照')
        os.makedirs(snap_dir, exist_ok=True)
        html_backed_up = False
        os.chmod(orig, stat.S_IWRITE)
        with open(os.path.join(snap_dir, os.path.basename(orig)), 'wb') as f:
            f.write(cur_orig_bytes)
        html_orig = os.path.splitext(orig)[0] + '.html'
        if os.path.isfile(html_orig):
            shutil.copy2(html_orig, os.path.join(snap_dir, os.path.basename(html_orig)))
            html_backed_up = True
        atomic_write_json(os.path.join(snap_dir, 'snapshot_meta.json'), {
            'proposal_id': prop_id,
            'original': orig,
            'original_sha256': cur_orig_sha,
            'newfile_sha256': cur_new_sha,
            'diff_sha256': recomputed_diff_sha,
            'html_backed_up': html_backed_up,
            'backed_up_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
            'approval_source': source_desc,
        })
        tmp_orig = orig + f'.tmp.{os.getpid()}'
        with open(tmp_orig, 'wb') as f:
            f.write(cur_new_bytes)
        os.replace(tmp_orig, orig)
        html_out = render_html_for(orig)
        arch = os.path.join(PENDING, '_archived')
        os.makedirs(arch, exist_ok=True)
        dst_arch = os.path.join(arch, prop_id)
        if os.path.exists(dst_arch):
            dst_arch = os.path.join(arch, f'{prop_id}_{datetime.datetime.now().strftime("%H%M%S")}')
        shutil.move(prop_dir, dst_arch)
        register_processed(prop_id, 'approve-edit', orig)
        audit('approve-edit',
              f'{prop_id} 生效（{source_desc}），HTML={"已联动重渲染" if html_out else "跳过"}',
              dst=orig)
        return True, f'{prop_id} -> {orig}（旧版快照: {snap_dir}）'


def _execute_edit_reject(prop_id, source_desc):
    """驳回单条待批修改并归档"""
    if not EDIT_ID_RE.match(prop_id):
        return False, f'非法申请 ID: {prop_id}'
    prop_dir = os.path.join(PENDING, prop_id)
    pj = os.path.join(prop_dir, 'proposal.json')
    if not os.path.isfile(pj):
        return False, f'待批修改不存在: {prop_id}'
    with open(pj, encoding='utf-8') as f:
        prop = json.load(f)
    arch = os.path.join(PENDING, '_archived')
    os.makedirs(arch, exist_ok=True)
    dst_arch = os.path.join(arch, prop_id + '_已驳回')
    if os.path.exists(dst_arch):
        dst_arch = os.path.join(arch, f'{prop_id}_已驳回_{datetime.datetime.now().strftime("%H%M%S")}')
    shutil.move(prop_dir, dst_arch)
    register_processed(prop_id, 'reject-edit', prop.get('original', ''))
    audit('reject-edit', f'{prop_id} 已驳回（{source_desc}）', src=prop.get('original', ''), dst=dst_arch)
    return True, f'{prop_id} 已驳回并归档至 {dst_arch}'


def cmd_approve_edit(args):
    prop_id = args.proposal_id
    prop_dir = os.path.join(PENDING, prop_id)
    pj = os.path.join(prop_dir, 'proposal.json')
    if not os.path.isfile(pj):
        print(f'[!] 申请不存在: {prop_id}'); sys.exit(1)
    with open(pj, encoding='utf-8') as f:
        prop = json.load(f)
    # 硬约束：必须真实交互式控制台，纯参数/管道/重定向调用一律拒绝
    if not is_real_tty():
        print('[拒绝] approve-edit 必须在交互式终端由管理员本人确认，禁止非交互/管道调用')
        audit('approve-edit', f'{prop_id} 非交互调用被拒绝', result='BLOCKED')
        sys.exit(5)
    print(f'申请: {prop_id}\n原文件: {prop["original"]}\n理由: {prop["reason"]}')
    try:
        phrase = input('请输入确认短语「确认修改」以执行覆盖: ').strip()
    except (EOFError, KeyboardInterrupt):
        print('[拒绝] 非交互输入或用户中止，已拒绝执行')
        audit('approve-edit', f'{prop_id} 非交互/中止被拒绝', result='BLOCKED')
        sys.exit(5)
    if phrase != '确认修改':
        print('[拒绝] 确认短语不匹配，已中止'); sys.exit(5)
    ok, msg = _execute_edit_approve(prop_id, 'tty-manual')
    if not ok:
        print(f'[拒绝] {msg}'); sys.exit(5)
    print(f'[OK] 修改已生效: {msg}')
    cmd_rebuild(None)
    set_formal_readonly(True)


def cmd_approve_edit_batch(args):
    if not is_real_tty():
        print('[拒绝] approve-edit-batch 必须在交互式终端由管理员本人确认，禁止非交互/管道调用')
        audit('approve-edit-batch', '非交互调用被拒绝', result='BLOCKED')
        sys.exit(5)
    ids = list(args.proposal_ids or [])
    if args.all:
        if os.path.isdir(PENDING):
            for fn in sorted(os.listdir(PENDING)):
                if fn != '_archived' and EDIT_ID_RE.match(fn) and os.path.isfile(os.path.join(PENDING, fn, 'proposal.json')):
                    ids.append(fn)
    if not ids:
        print('[!] 未指定任何待批修改 ID（可传 ID 列表或 --all）'); sys.exit(1)
    print(f'即将批量确认 {len(ids)} 条修改申请：')
    for pid in ids:
        pj = os.path.join(PENDING, pid, 'proposal.json')
        if os.path.isfile(pj):
            prop = json.load(open(pj, encoding='utf-8'))
            print(f'  - {pid} | {os.path.basename(prop.get("original", ""))} | {prop.get("reason", "")[:60]}')
        else:
            print(f'  - {pid} | [不存在]')
    try:
        phrase = input('请输入确认短语「确认修改」以执行批量覆盖: ').strip()
    except (EOFError, KeyboardInterrupt):
        print('[拒绝] 非交互输入或用户中止'); sys.exit(5)
    if phrase != '确认修改':
        print('[拒绝] 确认短语不匹配，已中止'); sys.exit(5)
    ok_cnt = 0
    for pid in ids:
        ok, msg = _execute_edit_approve(pid, 'tty-batch')
        print(f'  [{"OK" if ok else "失败"}] {msg}')
        if ok:
            ok_cnt += 1
    if ok_cnt:
        cmd_rebuild(None)
        set_formal_readonly(True)
    print(f'[完成] 批量生效 {ok_cnt}/{len(ids)} 条')


def _execute_edit_rollback(prop_id, source_desc='manual'):
    """从旧版快照无损还原原 .md 与原 .html（不自动 rebuild，由调用方统一 rebuild + lock）"""
    if not EDIT_ID_RE.match(prop_id):
        return False, f'非法申请 ID: {prop_id}'
    snap_dir = os.path.join(PENDING, '_archived', prop_id + '_旧版快照')
    if not os.path.isdir(snap_dir):
        return False, f'找不到旧版快照目录: {snap_dir}'
    orig = ''
    meta_path = os.path.join(snap_dir, 'snapshot_meta.json')
    if os.path.isfile(meta_path):
        orig = json.load(open(meta_path, encoding='utf-8')).get('original', '')
    if not orig:
        arch_pj = os.path.join(PENDING, '_archived', prop_id, 'proposal.json')
        if os.path.isfile(arch_pj):
            orig = json.load(open(arch_pj, encoding='utf-8')).get('original', '')
    if not orig:
        return False, f'无法定位原文件路径: {prop_id}'
    orig_abs = os.path.abspath(orig)
    formal_abs = os.path.abspath(FORMAL)
    if not (orig_abs == formal_abs or orig_abs.startswith(formal_abs + os.sep)):
        audit('rollback-edit', f'{prop_id} 回滚路径越界被拒绝: {orig_abs}', result='BLOCKED')
        return False, f'目标文件不在正式库目录内: {orig}'
    snap_md = os.path.join(snap_dir, os.path.basename(orig))
    if not os.path.isfile(snap_md):
        return False, f'快照中缺少旧版 .md 文件: {snap_md}'
    pre_dir = os.path.join(snap_dir, '_before_rollback_' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    os.makedirs(pre_dir, exist_ok=True)
    if os.path.isfile(orig):
        os.chmod(orig, stat.S_IWRITE)
        shutil.copy2(orig, os.path.join(pre_dir, os.path.basename(orig)))
    html_orig = os.path.splitext(orig)[0] + '.html'
    if os.path.isfile(html_orig):
        os.chmod(html_orig, stat.S_IWRITE)
        shutil.copy2(html_orig, os.path.join(pre_dir, os.path.basename(html_orig)))
    shutil.copy2(snap_md, orig)
    snap_html = os.path.join(snap_dir, os.path.basename(html_orig))
    if os.path.isfile(snap_html):
        shutil.copy2(snap_html, html_orig)
        html_mode = '从快照原样还原'
    else:
        render_html_for(orig)
        html_mode = '联动重渲染'
    audit('rollback-edit', f'{prop_id} 已从旧版快照回滚（{source_desc}，HTML={html_mode}）', src=snap_md, dst=orig)
    return True, f'{prop_id} -> {orig}（HTML {html_mode}，回滚前现场: {pre_dir}）'


def _consume_approval_file(receipt_path, expected_channel=None):
    """校验并核销单份知识库远程审批回执，返回 (ok_bool, changed_bool, summary_msg)"""
    if not os.path.isfile(receipt_path):
        return False, False, f'回执文件不存在: {receipt_path}'
    try:
        with open(receipt_path, 'r', encoding='utf-8') as f:
            rec = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        audit('apply-approval', f'回执解析失败: {e}', src=receipt_path, result='BLOCKED')
        return False, False, f'回执 JSON 解析失败: {e}'
    if not isinstance(rec, dict):
        audit('apply-approval', '回执格式不是 JSON 对象', src=receipt_path, result='BLOCKED')
        return False, False, '回执必须是 JSON 对象'

    # 非知识库类回执（如 PROJECT_DECISION / GLOBAL_STOP）留给 board_dispatcher.py 核销
    kind = str(rec.get('kind') or 'KB_EDIT').strip().upper()
    if kind in ('PROJECT_DECISION', 'GLOBAL_STOP'):
        return True, False, f'跳过非知识库回执 kind={kind}（交由 board_dispatcher.py 处理）'

    app_id = str(rec.get('approval_id') or '').strip()
    approved_by = str(rec.get('approved_by') or '').strip()
    channel = str(rec.get('channel') or '').strip()
    decision = str(rec.get('decision') or '').strip().upper()
    edit_ids = rec.get('edit_ids')
    diff_hashes = rec.get('diff_hashes') or {}
    orig_hashes = rec.get('original_hashes') or {}
    new_hashes = rec.get('newfile_hashes') or {}
    note = str(rec.get('note') or '').strip()

    if not APPROVAL_ID_RE.match(app_id):
        audit('apply-approval', f'非法 approval_id: {app_id}', src=receipt_path, result='BLOCKED')
        return False, False, f'非法 approval_id: {app_id}'
    expected_owner = os.environ.get('WB_OWNER_NAME', 'owner').strip() or 'owner'
    if approved_by != expected_owner:
        audit('apply-approval', f'{app_id} approved_by 非授权审批人: {approved_by}', src=receipt_path, result='BLOCKED')
        return False, False, f'approved_by 必须为「{expected_owner}」，当前: {approved_by}'
    if channel not in ALLOWED_APPROVAL_CHANNELS:
        audit('apply-approval', f'{app_id} 非法审批通道: {channel}', src=receipt_path, result='BLOCKED')
        return False, False, f'不允许的审批通道 channel={channel}（仅允许 {ALLOWED_APPROVAL_CHANNELS}）'
    if expected_channel and channel != expected_channel:
        audit('apply-approval', f'{app_id} 通道与目录不匹配: {channel} != {expected_channel}',
              src=receipt_path, result='BLOCKED')
        return False, False, f'通道不匹配: 文件位于 {expected_channel} 但声明 channel={channel}'
    if decision not in ('APPROVE', 'REJECT', 'ROLLBACK'):
        audit('apply-approval', f'{app_id} 非法 decision: {decision}', src=receipt_path, result='BLOCKED')
        return False, False, f'decision 必须为 APPROVE / REJECT / ROLLBACK，当前: {decision}'
    if not isinstance(edit_ids, list) or not edit_ids or not all(isinstance(x, str) for x in edit_ids):
        audit('apply-approval', f'{app_id} edit_ids 无效', src=receipt_path, result='BLOCKED')
        return False, False, 'edit_ids 必须是非空字符串列表'
    if not isinstance(diff_hashes, dict):
        return False, False, 'diff_hashes 若提供必须是字典'

    processed_items = load_processed().get('items', {})
    if app_id in processed_items:
        audit('apply-approval', f'{app_id} 重复回执重放被拦截', src=receipt_path, result='BLOCKED')
        return False, False, f'回执 {app_id} 已核销过，拒绝重放'

    source_desc = f'channel={channel} approval_id={app_id}' + (f' note={note[:40]}' if note else '')
    applied, failed = [], []
    for eid in edit_ids:
        eid = eid.strip()
        if decision == 'APPROVE':
            ok, msg = _execute_edit_approve(
                eid,
                source_desc,
                expected_diff_sha=diff_hashes.get(eid, ''),
                expected_original_sha=orig_hashes.get(eid, '') if isinstance(orig_hashes, dict) else '',
                expected_newfile_sha=new_hashes.get(eid, '') if isinstance(new_hashes, dict) else '',
            )
        elif decision == 'ROLLBACK':
            ok, msg = _execute_edit_rollback(eid, source_desc)
        else:
            ok, msg = _execute_edit_reject(eid, source_desc)
        if ok:
            applied.append(eid)
            print(f'  [OK] {msg}')
        else:
            failed.append((eid, msg))
            print(f'  [拒绝/失败] {eid}: {msg}')

    if not applied and failed:
        audit('apply-approval', f'{app_id} 全部条目失败（{len(failed)} 条）', src=receipt_path, result='BLOCKED')
        return False, False, f'{app_id} 未生效任何条目，失败 {len(failed)} 条'

    register_processed(app_id, f'approval-{decision.lower()}', ','.join(applied))
    os.makedirs(APPROVALS_PROCESSED, exist_ok=True)
    dst_proc = os.path.join(APPROVALS_PROCESSED, f'{channel}__{os.path.basename(receipt_path)}')
    if os.path.exists(dst_proc):
        dst_proc = os.path.join(
            APPROVALS_PROCESSED,
            f'{channel}__{datetime.datetime.now().strftime("%H%M%S")}__{os.path.basename(receipt_path)}'
        )
    shutil.move(receipt_path, dst_proc)
    audit('apply-approval',
          f'{app_id} ({channel}/{decision}) 核销完成: 成功 {len(applied)} 条，失败 {len(failed)} 条',
          src=receipt_path, dst=dst_proc, result='OK' if not failed else 'WARN')
    return (len(failed) == 0), (decision in ('APPROVE', 'ROLLBACK') and len(applied) > 0), (
        f'{app_id} ({channel}/{decision}): 成功 {len(applied)}/{len(edit_ids)} 条，已归档回执 -> {dst_proc}'
    )


def cmd_apply_approval(args):
    ok, changed, msg = _consume_approval_file(args.receipt_path)
    if changed:
        cmd_rebuild(None)
        set_formal_readonly(True)
    print(f'[{"OK" if ok else "拒绝"}] {msg}')
    if not ok:
        sys.exit(5)


def cmd_apply_approvals(_args):
    found = []
    for ch in ALLOWED_APPROVAL_CHANNELS:
        ch_dir = os.path.join(APPROVALS_DIR, ch)
        if not os.path.isdir(ch_dir):
            continue
        for fn in sorted(os.listdir(ch_dir)):
            if fn.startswith('APP-') and fn.endswith('.json'):
                fp = os.path.join(ch_dir, fn)
                if os.path.isfile(fp):
                    found.append((ch, fp))
    if not found:
        print('[OK] 当前无待核销的远程审批回执。')
        return
    print(f'发现 {len(found)} 份待核销远程审批回执：')
    any_changed = False
    ok_cnt = 0
    for ch, fp in found:
        print(f'-> 处理 [{ch}] {os.path.basename(fp)}')
        ok, changed, msg = _consume_approval_file(fp, expected_channel=ch)
        print(f'   [{"OK" if ok else "拒绝"}] {msg}')
        if ok:
            ok_cnt += 1
        if changed:
            any_changed = True
    if any_changed:
        cmd_rebuild(None)
        set_formal_readonly(True)
    print(f'[完成] 核销回执 {ok_cnt}/{len(found)} 份')
    if ok_cnt < len(found):
        sys.exit(5)


def cmd_rollback_edit(args):
    ok, msg = _execute_edit_rollback(args.proposal_id, 'cli-manual')
    if not ok:
        print(f'[!] {msg}'); sys.exit(1)
    cmd_rebuild(None)
    set_formal_readonly(True)
    print(f'[OK] 已一键回滚 {msg}')

def set_formal_readonly(readonly=True):
    n = 0
    for root, _d, files in os.walk(FORMAL):
        for fn in files:
            p = os.path.join(root, fn)
            try:
                os.chmod(p, stat.S_IREAD if readonly else stat.S_IWRITE)
                n += 1
            except OSError:
                pass
    return n

def cmd_lock_formal(_a):
    n = set_formal_readonly(True)
    audit('lock-formal', f'{n} 个文件设为只读')
    print(f'[OK] 正式库 {n} 个文件已设为只读（防误写）')

def cmd_unlock_formal(_a):
    n = set_formal_readonly(False)
    audit('unlock-formal', f'{n} 个文件解除只读')
    print(f'[OK] 正式库 {n} 个文件已解除只读')

def cmd_audit(_a):
    issues = []
    docs = scan_formal()
    ids, hashes, names = {}, {}, {}
    for p, rel, cat in docs:
        d = extract_meta(p, rel, cat)
        if d['kb_id']:
            ids.setdefault(d['kb_id'], []).append(rel)
        hashes.setdefault(d['content_hash'], []).append(rel)
        names.setdefault(os.path.basename(rel).lower(), []).append(rel)
        if check_filename_safe(os.path.basename(rel)):
            issues.append(f'[危险字符] {rel}')
        html_rel = os.path.splitext(rel)[0] + '.html'
        html_abs = os.path.join(FORMAL, html_rel)
        if not os.path.isfile(html_abs):
            issues.append(f'[缺HTML] {rel}')
        elif os.path.getmtime(html_abs) < os.path.getmtime(p) - 1:
            issues.append(f'[HTML过期] {rel}（html_mtime < md_mtime）')
    for kid, rels in ids.items():
        if len(rels) > 1:
            issues.append(f'[kb_id重复] {kid}: {rels}')
    for h, rels in hashes.items():
        if len(rels) > 1:
            issues.append(f'[内容指纹重复] {h}: {rels}')
    for nm, rels in names.items():
        if len(rels) > 1:
            issues.append(f'[大小写重名] {nm}: {rels}')
    # 待审区滞留（修复：02_待批修改_人工审批 下是 EDIT-* 子目录，需同时检查目录与文件）
    for area, tag in ((STAGING, '待审新增'), (PENDING, '待批修改')):
        if os.path.isdir(area):
            for fn in sorted(os.listdir(area)):
                if fn in ('_archived', '.locks'):
                    continue
                fp = os.path.join(area, fn)
                if os.path.isfile(fp) or (area == PENDING and os.path.isdir(fp)):
                    issues.append(f'[{tag}滞留] {fn}')
    print(f'=== 知识库体检（正式库 {len(docs)} 篇 .md）===')
    if not issues:
        print('全部通过，无异常。')
    else:
        for i in issues:
            print(' ', i)
    audit('audit', f'{len(issues)} 个问题' if issues else '无异常',
          result='WARN' if issues else 'OK')
    return issues

def main():
    ap = argparse.ArgumentParser(description='本地知识库门禁与索引工具')
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('rebuild')
    p = sub.add_parser('submit-new'); p.add_argument('path')
    p = sub.add_parser('approve-new'); p.add_argument('submission'); p.add_argument('--category', default=None)
    p = sub.add_parser('reject-new'); p.add_argument('submission')
    p = sub.add_parser('propose-edit'); p.add_argument('original'); p.add_argument('newfile'); p.add_argument('reason')
    p = sub.add_parser('approve-edit'); p.add_argument('proposal_id')
    p = sub.add_parser('approve-edit-batch'); p.add_argument('proposal_ids', nargs='*'); p.add_argument('--all', action='store_true')
    p = sub.add_parser('apply-approval'); p.add_argument('receipt_path')
    sub.add_parser('apply-approvals')
    p = sub.add_parser('rollback-edit'); p.add_argument('proposal_id')
    sub.add_parser('lock-formal')
    sub.add_parser('unlock-formal')
    sub.add_parser('audit')
    args = ap.parse_args()
    {
        'rebuild': cmd_rebuild, 'submit-new': cmd_submit_new, 'approve-new': cmd_approve_new,
        'reject-new': cmd_reject_new, 'propose-edit': cmd_propose_edit, 'approve-edit': cmd_approve_edit,
        'approve-edit-batch': cmd_approve_edit_batch, 'apply-approval': cmd_apply_approval,
        'apply-approvals': cmd_apply_approvals, 'rollback-edit': cmd_rollback_edit,
        'lock-formal': cmd_lock_formal, 'unlock-formal': cmd_unlock_formal, 'audit': cmd_audit,
    }[args.cmd](args)

if __name__ == '__main__':
    main()
