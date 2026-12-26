#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
workbench/server.py — 个人多 Agent 轻量审批工作台后端（方案 C · v1.0）

架构原则（严格遵循 State over Action + 单向审批回执协议 v1.3）：
  1. 零第三方依赖（纯 Python 3 标准库），天然免疫离线/依赖链风险
  2. 对 KnowledgeBase/ 与 _dispatch/dispatch_board.json 严格只读（绝不直接修改，避免云端同步隔离冲突）
  3. 唯一写路径：<DATA_ROOT>/_dispatch/approvals/web-workbench/APP-<YYYYMMDD-HHMMSS>-<4hex>.json
     由本机 sync.py --apply-approvals 单向拉回并经 kb_gatekeeper.py + board_dispatcher.py 核销
  4. 物理隔离硬红线：DATA_ROOT 严禁指向或访问 /data/isolated-peer
  5. 安全鉴权：高熵访问口令（环境变量 WB_WORKBENCH_TOKEN）+ HMAC-SHA256 签名 HttpOnly Cookie + IP 限流
"""
import os
import re
import sys
import json
import time
import hmac
import shutil
import sqlite3
import tempfile
import hashlib
import secrets
import datetime
import threading
import subprocess
from urllib.parse import urlparse, parse_qs
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

if __package__:
    from .a2ui import build_report_a2ui_surface, extract_a2ui_from_text, extract_report_verdict, sanitize_a2ui_surface
else:
    from a2ui import build_report_a2ui_surface, extract_a2ui_from_text, extract_report_verdict, sanitize_a2ui_surface

VERSION = '1.9.4'
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
PUBLIC_STATIC = {
    '/tokens.css': 'text/css; charset=utf-8',
    '/tokens-mobile.css': 'text/css; charset=utf-8',
    '/manifest.webmanifest': 'application/manifest+json; charset=utf-8',
    '/sw.js': 'application/javascript; charset=utf-8',
    '/a2ui.js': 'application/javascript; charset=utf-8',
    '/icon.svg': 'image/svg+xml',
    '/icon-192.png': 'image/png',
    '/icon-512.png': 'image/png',
}
NEW_API_DB = os.environ.get('WB_NEW_API_DB', '/data/new-api/data/one-api.db')
NEW_API_CNY_RATE = float(os.environ.get('WB_NEW_API_CNY_RATE', '7.2'))

HOST = os.environ.get('WB_HOST', '127.0.0.1')
PORT = int(os.environ.get('WB_PORT', '8910'))
DATA_ROOT = os.path.abspath(os.environ.get('WB_DATA_ROOT', '/data/agent-primary/projects'))
AUTH_TOKEN = os.environ.get('WB_WORKBENCH_TOKEN', '').strip()
SECRETARY_EMBED_URL = os.environ.get('WB_SECRETARY_URL', '').strip()
if 'isolated-peer' in SECRETARY_EMBED_URL.lower() or '/b/' in SECRETARY_EMBED_URL.lower():
    SECRETARY_EMBED_URL = ''
SECRETARY_CHAT_FILE = os.environ.get('WB_CHAT_FILE', '/tmp/wb_a_secretary_chat.json')
CANVAS_RESEARCH_FILE = os.environ.get('WB_RESEARCH_FILE', '/tmp/wb_a_canvas_research.json')
AUTO_RESEARCH_QUEUE_FILE = os.environ.get('WB_AUTO_RESEARCH_FILE', '/tmp/wb_a_auto_research_queue.json')
AUTO_RESEARCH_DEDUPE_DAYS = 7
CANVAS_RESEARCH_DAILY_CAP = 10
CANVAS_RESEARCH_TIMEOUT_SEC = 660
SECRETARY_CONTAINER = 'agent-primary'  # 硬编码锁死 agent-primary，绝不触碰 isolated-peer
SECRETARY_MODELS = [
    {'id': '', 'label': '默认模型（容器当前）'},
    {'id': 'deepseek-v4.1-flash', 'label': 'DeepSeek V4.1 Flash（极速主力）'},
    {'id': 'deepseek-v4-pro', 'label': 'DeepSeek V4 Pro（深度推理）'},
    {'id': 'glm-5.4', 'label': 'GLM 5.4（综合均衡）'},
    {'id': 'glm-5.3-flash', 'label': 'GLM 5.3 Flash（轻量快）'},
    {'id': 'kimi-k3.1-pro', 'label': 'Kimi K3.1 Pro（长文调研）'},
    {'id': 'kimi-k3.1-pro-highspeed', 'label': 'Kimi K3.1 Pro 高速版'},
    {'id': 'minimax-m4', 'label': 'MiniMax M4'},
    {'id': 'hy4flash-free', 'label': '混元 4 Flash（免费）'},
    {'id': 'step-5', 'label': 'Step 5'},
]
SECRETARY_MODEL_IDS = {m['id'] for m in SECRETARY_MODELS}
_CHAT_LOCK = threading.Lock()
_CHAT_BUSY = False
COOKIE_NAME = 'wb_workbench_session'
COOKIE_PATH = os.environ.get('WB_COOKIE_PATH', '/').strip() or '/'
SESSION_TTL_SEC = 30 * 24 * 3600

# 物理隔离硬断言
if 'isolated-peer' in DATA_ROOT.replace('\\', '/').lower():
    raise RuntimeError('安全红线触发：严禁指向或访问 isolated-peer 目录！')

EDIT_ID_RE = re.compile(r'^EDIT-[0-9A-Za-z_-]{6,64}$')
REMOTE_TASK_ID_RE = re.compile(r'^RT-[0-9]{8}-[0-9]{6}-[0-9a-fA-F]{4,8}$')
REMOTE_TASK_ACTIONS = ('APPROVE_PLAN', 'CANCEL', 'ACCEPT')
REMOTE_FORBIDDEN_PATTERNS = [
    re.compile(r'isolated-peer', re.I),
    re.compile(r'_private_self_only', re.I),
    re.compile(r'CONFIDENTIAL_CORP', re.I),
    re.compile(r'\bgit\s+push\b', re.I),
    re.compile(r'publish\.sh', re.I),
    re.compile(r'\brm\s+-rf\b', re.I),
    re.compile(r'永久删除|彻底删库|删库', re.I),
]
PROJECT_TRANSITIONS = {
    'APPROVE_IDEA':   ({'IDEA', 'RESEARCHING', 'WAIT_USER_DECISION'}, 'PRD_READY'),
    'REJECT_IDEA':    ({'IDEA', 'RESEARCHING', 'WAIT_USER_DECISION'}, 'PAUSED'),
    'APPROVE_PRD':    ({'PRD_READY', 'WAIT_USER_APPROVAL'}, 'QUEUED'),
    'REJECT_PRD':     ({'WAIT_USER_APPROVAL'}, 'PRD_READY'),
    'START_DEV':      ({'QUEUED', 'PAUSED', 'REWORK', 'PRD_READY'}, 'ACTIVE_DEV'),
    'ACCEPT_PROJECT': ({'WAIT_USER_ACCEPTANCE', 'DEMO_REVIEW'}, 'DONE'),
    'REQUEST_REWORK': ({'WAIT_USER_ACCEPTANCE', 'DEMO_REVIEW'}, 'REWORK'),
    'PAUSE_PROJECT':  ({'ACTIVE_DEV', 'QUEUED', 'REWORK', 'WAIT_USER_ACCEPTANCE', 'WAIT_USER_DECISION', 'WAIT_USER_APPROVAL', 'PRD_READY'}, 'PAUSED'),
}

# 简单内存级 IP 登录防爆破限流（10 分钟错 8 次锁 5 分钟）
_RATE_LOCK = threading.Lock()
_LOGIN_FAILS = {}  # ip -> [timestamps]
_LOCKED_UNTIL = {}  # ip -> epoch


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def sign_session(exp_epoch):
    msg = f'liang:{exp_epoch}'.encode('utf-8')
    sig = hmac.new(AUTH_TOKEN.encode('utf-8'), msg, hashlib.sha256).hexdigest()
    return f'{exp_epoch}.{sig}'


def verify_session(token_val):
    if not AUTH_TOKEN or not token_val or '.' not in token_val:
        return False
    parts = token_val.split('.', 1)
    try:
        exp_epoch = int(parts[0])
    except ValueError:
        return False
    if exp_epoch < int(time.time()):
        return False
    expected = sign_session(exp_epoch)
    return hmac.compare_digest(token_val, expected)


def check_rate_limit(ip):
    now = time.time()
    with _RATE_LOCK:
        until = _LOCKED_UNTIL.get(ip, 0)
        if now < until:
            return False, int(until - now)
    return True, 0


def record_login_failure(ip):
    now = time.time()
    with _RATE_LOCK:
        arr = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 600]
        arr.append(now)
        _LOGIN_FAILS[ip] = arr
        if len(arr) >= 8:
            _LOCKED_UNTIL[ip] = now + 300
            _LOGIN_FAILS[ip] = []


def clear_login_failure(ip):
    with _RATE_LOCK:
        _LOGIN_FAILS.pop(ip, None)
        _LOCKED_UNTIL.pop(ip, None)


def read_json_safe(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_pending_edits(root):
    pending_dir = os.path.join(root, 'KnowledgeBase', '02_待批修改_人工审批')
    items = []
    if not os.path.isdir(pending_dir):
        return items
    for name in sorted(os.listdir(pending_dir)):
        if name == '_archived' or not EDIT_ID_RE.match(name):
            continue
        pdir = os.path.join(pending_dir, name)
        pj = os.path.join(pdir, 'proposal.json')
        if not os.path.isfile(pj):
            continue
        prop = read_json_safe(pj, {})
        diff_path = os.path.join(pdir, 'change.diff')
        diff_lines = []
        diff_sha = prop.get('diff_sha256') or ''
        if os.path.isfile(diff_path):
            try:
                with open(diff_path, 'r', encoding='utf-8', errors='replace') as f:
                    diff_lines = [ln.rstrip('\r\n') for ln in f.readlines()[:400]]
                if not diff_sha:
                    diff_sha = file_sha256(diff_path)
            except OSError:
                pass
        add_cnt = sum(1 for l in diff_lines if l.startswith('+') and not l.startswith('+++'))
        del_cnt = sum(1 for l in diff_lines if l.startswith('-') and not l.startswith('---'))
        orig = prop.get('original', '')
        orig_name = os.path.basename(orig.replace('\\', '/')) if orig else name
        cat = ''
        norm_orig = orig.replace('\\', '/')
        if '00_正式库/' in norm_orig:
            tail = norm_orig.split('00_正式库/', 1)[1]
            cat = tail.split('/', 1)[0] if '/' in tail else ''
        items.append({
            'id': prop.get('proposal_id') or name,
            'title': orig_name,
            'category': cat or '正式库文档',
            'original': orig,
            'reason': prop.get('reason') or '',
            'created_at': prop.get('created_at') or '',
            'diff_sha256': diff_sha,
            'add_lines': add_cnt,
            'del_lines': del_cnt,
            'diff_lines': diff_lines,
        })
    return items


def read_audit_history(root):
    audit_path = os.path.join(root, 'KnowledgeBase', 'kb_audit.jsonl')
    approved = []
    rolled_back = set()
    if not os.path.isfile(audit_path):
        return approved
    try:
        with open(audit_path, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()[-400:]
    except OSError:
        return approved
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        op = rec.get('op', '')
        detail = rec.get('detail', '')
        res = rec.get('result', '')
        if res != 'OK':
            continue
        m_edit = re.search(r'(EDIT-[0-9A-Za-z_-]+)', detail)
        if not m_edit:
            continue
        eid = m_edit.group(1)
        if op == 'rollback-edit':
            rolled_back.add(eid)
        elif op == 'approve-edit':
            m_ch = re.search(r'channel=([A-Za-z0-9_-]+)', detail)
            m_app = re.search(r'approval_id=(APP-[0-9A-Za-z_-]+)', detail)
            dst = rec.get('dst', '')
            approved.append({
                'id': eid,
                'doc': os.path.basename(dst.replace('\\', '/')) if dst else eid,
                'channel': m_ch.group(1) if m_ch else 'tty',
                'receipt': m_app.group(1) if m_app else '本机终端',
                'time': rec.get('ts', '')[:19].replace('T', ' '),
                'rolled_back': False,
            })
    # 按最新在前去重，并标记已回滚
    seen = set()
    out = []
    for item in reversed(approved):
        if item['id'] in seen:
            continue
        seen.add(item['id'])
        item['rolled_back'] = item['id'] in rolled_back
        out.append(item)
    return out[:30]


def read_queued_receipts(root):
    out = []
    for ch in ('web-workbench', 'agent-primary'):
        d = os.path.join(root, '_dispatch', 'approvals', ch)
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not (fn.startswith('APP-') and fn.endswith('.json')):
                continue
            fp = os.path.join(d, fn)
            if not os.path.isfile(fp):
                continue
            rec = read_json_safe(fp, None)
            if isinstance(rec, dict):
                rec['_file'] = fn
                rec['_channel_dir'] = ch
                out.append(rec)
    return out


def build_kb_stats(root):
    cat = read_json_safe(os.path.join(root, 'KnowledgeBase', 'kb_catalog.json'), {})
    docs = cat.get('documents') or []
    by_cat = {}
    day_add = {}
    today = datetime.date.today()
    days = [(today - datetime.timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    for d in days:
        day_add[d] = 0
    for doc in docs:
        c = doc.get('category') or '_root'
        by_cat[c] = by_cat.get(c, 0) + 1
        upd = str(doc.get('updated_at') or '')[:10]
        if upd in day_add:
            day_add[upd] += 1

    day_app = {d: 0 for d in days}
    audit_path = os.path.join(root, 'KnowledgeBase', 'kb_audit.jsonl')
    if os.path.isfile(audit_path):
        try:
            with open(audit_path, 'r', encoding='utf-8', errors='replace') as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get('op') == 'approve-edit' and rec.get('result') == 'OK':
                        dt = str(rec.get('ts') or '')[:10]
                        if dt in day_app:
                            day_app[dt] += 1
        except OSError:
            pass

    trend = [{'date': d[5:], 'add': day_add[d], 'approve': day_app[d]} for d in days]
    return {
        'doc_count': int(cat.get('doc_count') or len(docs)),
        'rebuilt_at': cat.get('rebuilt_at') or '',
        'by_category': by_cat,
        'trend_7d': trend,
    }


def read_new_api_stats(db_path=NEW_API_DB):
    """严格只读查询同机 New-API SQLite 账单、渠道与虚拟令牌配额（绝不查 key/password/access_token）。"""
    empty = {
        'available': False, 'gateway_url': 'https://workbench.example.com/v1',
        'channels': [], 'tokens': [],
        'today': {'requests': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'cost_usd': 0.0, 'cost_cny': 0.0},
        'month': {'requests': 0, 'prompt_tokens': 0, 'completion_tokens': 0, 'cost_usd': 0.0, 'cost_cny': 0.0},
        'by_model': [], 'recent_logs': [], 'alerts': [],
    }
    if not db_path or not os.path.isfile(db_path):
        return empty

    def _query(con):
        cur = con.cursor()
        # QuotaPerUnit 默认 500000 = $1.00
        qpu = 500000.0
        try:
            row = cur.execute("SELECT value FROM options WHERE key='QuotaPerUnit'").fetchone()
            if row and float(row[0]) > 0:
                qpu = float(row[0])
        except Exception:
            pass

        def q2usd(q):
            return round(float(q or 0) / qpu, 4)

        def q2cny(q):
            return round((float(q or 0) / qpu) * NEW_API_CNY_RATE, 4)

        ch_st = {1: '启用', 2: '手动禁用', 3: '自动禁用'}
        channels = []
        for cid, name, ctype, st, uq, models in cur.execute(
            'SELECT id, name, type, status, used_quota, models FROM channels ORDER BY id'
        ).fetchall():
            m_list = [x.strip() for x in str(models or '').split(',') if x.strip()]
            channels.append({
                'id': int(cid), 'name': str(name or f'渠道#{cid}'), 'type': int(ctype or 0),
                'status': int(st or 0), 'status_label': ch_st.get(int(st or 0), str(st)),
                'used_usd': q2usd(uq), 'used_cny': q2cny(uq),
                'models_count': len(m_list), 'models_preview': ', '.join(m_list[:4]),
            })

        tk_st = {1: '正常启用', 2: '已禁用', 3: '已过期', 4: '已耗尽熔断'}
        tokens = []
        alerts = []
        for tid, name, st, uq, rq, unlim, exp in cur.execute(
            'SELECT id, name, status, used_quota, remain_quota, unlimited_quota, expired_time '
            'FROM tokens WHERE deleted_at IS NULL ORDER BY id'
        ).fetchall():
            st_i = int(st or 0)
            is_unlim = bool(unlim)
            used_u = q2usd(uq)
            rem_u = q2usd(rq)
            used_c = q2cny(uq)
            rem_c = q2cny(rq)
            tot_q = float(uq or 0) + float(rq or 0)
            pct = 0.0 if is_unlim else (round((float(uq or 0) / tot_q) * 100, 1) if tot_q > 0 else 100.0)
            tname = str(name or f'令牌#{tid}')
            tokens.append({
                'id': int(tid), 'name': tname, 'status': st_i,
                'status_label': tk_st.get(st_i, str(st_i)),
                'unlimited': is_unlim, 'used_usd': used_u, 'remain_usd': rem_u,
                'used_cny': used_c, 'remain_cny': rem_c, 'pct_used': pct,
                'expired_time': int(exp or -1),
            })
            if st_i == 4:
                alerts.append(f'令牌「{tname}」额度已耗尽触发熔断')
            elif st_i == 2:
                alerts.append(f'令牌「{tname}」当前已手动禁用')
            elif st_i == 1 and is_unlim:
                alerts.append(f'令牌「{tname}」当前为无限额度（建议在 New-API 设硬上限）')
            elif st_i == 1 and not is_unlim and pct >= 80.0:
                alerts.append(f'令牌「{tname}」额度已用 {pct}%（剩 ¥{rem_c:.2f}）')

        now_dt = datetime.datetime.now().astimezone()
        day_start = int(now_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        mon_start = int(now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())

        def agg_since(ts_cut):
            row = cur.execute(
                'SELECT COUNT(*), COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), COALESCE(SUM(quota),0) '
                'FROM logs WHERE type=2 AND created_at >= ?', (ts_cut,)
            ).fetchone()
            return {
                'requests': int(row[0] or 0),
                'prompt_tokens': int(row[1] or 0),
                'completion_tokens': int(row[2] or 0),
                'cost_usd': q2usd(row[3]),
                'cost_cny': q2cny(row[3]),
            }

        today_s = agg_since(day_start)
        month_s = agg_since(mon_start)

        by_model = []
        for mn, cnt, pt, ct, qt in cur.execute(
            'SELECT model_name, COUNT(*), COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), COALESCE(SUM(quota),0) '
            'FROM logs WHERE type=2 AND created_at >= ? GROUP BY model_name ORDER BY SUM(quota) DESC LIMIT 6',
            (mon_start,)
        ).fetchall():
            by_model.append({
                'model_name': str(mn or '-'), 'requests': int(cnt or 0),
                'prompt_tokens': int(pt or 0), 'completion_tokens': int(ct or 0),
                'cost_usd': q2usd(qt), 'cost_cny': q2cny(qt),
            })

        recent_logs = []
        for ts, tname, mn, pt, ct, qt, ut in cur.execute(
            'SELECT created_at, token_name, model_name, prompt_tokens, completion_tokens, quota, use_time '
            'FROM logs WHERE type=2 ORDER BY id DESC LIMIT 6'
        ).fetchall():
            ts_str = datetime.datetime.fromtimestamp(int(ts or 0)).strftime('%m-%d %H:%M') if ts else '-'
            recent_logs.append({
                'ts': ts_str, 'token_name': str(tname or '-'), 'model_name': str(mn or '-'),
                'prompt_tokens': int(pt or 0), 'completion_tokens': int(ct or 0),
                'use_time': int(ut or 0), 'cost_usd': q2usd(qt), 'cost_cny': q2cny(qt),
            })

        return {
            'available': True,
            'gateway_url': 'https://workbench.example.com/v1',
            'cny_rate': NEW_API_CNY_RATE,
            'channels': channels,
            'tokens': tokens,
            'today': today_s,
            'month': month_s,
            'by_model': by_model,
            'recent_logs': recent_logs,
            'alerts': alerts,
        }

    try:
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=2)
        try:
            return _query(con)
        finally:
            con.close()
    except Exception:
        try:
            with tempfile.TemporaryDirectory() as td:
                for suf in ('', '-wal', '-shm'):
                    src = db_path + suf
                    if os.path.exists(src):
                        shutil.copy2(src, os.path.join(td, 'db' + suf))
                con = sqlite3.connect(os.path.join(td, 'db'), timeout=2)
                try:
                    return _query(con)
                finally:
                    con.close()
        except Exception:
            return empty


def build_topology_meta(root):
    # 1. 待消费云端入库事件
    evt_dir = os.path.join(root, '_dispatch', 'inbox_events', 'agent-primary')
    evt_items = []
    if os.path.isdir(evt_dir):
        for fn in sorted(os.listdir(evt_dir), reverse=True):
            if not fn.endswith('.json'):
                continue
            fp = os.path.join(evt_dir, fn)
            rec = read_json_safe(fp, {})
            evt_items.append({
                'file': fn,
                'url': str(rec.get('url') or ''),
                'platform': str(rec.get('platform') or ''),
                'note': str(rec.get('note') or '')[:160],
                'submitted_at': str(rec.get('submitted_at') or ''),
            })

    # 2. 入库台账汇总
    links_raw = read_json_safe(os.path.join(root, '_dispatch', 'inbox_links.json'), {})
    links_arr = links_raw.get('items', links_raw) if isinstance(links_raw, dict) else links_raw
    links_arr = links_arr if isinstance(links_arr, list) else []
    links_done = sum(1 for x in links_arr if isinstance(x, dict) and x.get('status') == 'DONE')
    links_pend = sum(1 for x in links_arr if isinstance(x, dict) and x.get('status') == 'PENDING')

    # 3. 可行性报告 & 定期整理单（含子目录内 report*.md）
    rep_dir = os.path.join(root, '_dispatch', '01_可行性报告')
    reports = []
    if os.path.isdir(rep_dir):
        entries = []
        for dirpath, _dirnames, filenames in os.walk(rep_dir):
            for fn in filenames:
                if not fn.endswith('.md'):
                    continue
                fp = os.path.join(dirpath, fn)
                rel = os.path.relpath(fp, rep_dir).replace('\\', '/')
                try:
                    st = os.stat(fp)
                    entries.append((st.st_mtime, rel, st.st_size))
                except OSError:
                    continue
        for mt, rel, sz in sorted(entries, reverse=True)[:40]:
            reports.append({
                'name': rel,
                'mtime': datetime.datetime.fromtimestamp(mt).strftime('%Y-%m-%d %H:%M'),
                'size': sz,
            })

    # 4. 待审新增知识数
    new_kb_dir = os.path.join(root, 'KnowledgeBase', '01_待审新增_决策脑审')
    pending_new_kb = 0
    if os.path.isdir(new_kb_dir):
        pending_new_kb = sum(1 for fn in os.listdir(new_kb_dir) if fn.endswith('.md'))

    # 5. 开发 Agent 最近运行记录（兼容 RUN-* 与 CDX-*，仅安全摘要字段，零密钥）
    runs_dir = os.path.join(root, '_dispatch', 'logs', 'dev_runs')
    dev_runs = []
    if os.path.isdir(runs_dir):
        for fn in sorted(os.listdir(runs_dir), reverse=True):
            if not ((fn.startswith('RUN-') or fn.startswith('CDX-')) and fn.endswith('.json')):
                continue
            rec = read_json_safe(os.path.join(runs_dir, fn), {})
            if not isinstance(rec, dict):
                continue
            tkt = str(rec.get('ticket') or '')
            dev_runs.append({
                'run_id': str(rec.get('run_id') or fn[:-5]),
                'engine': str(rec.get('engine') or ('codex' if fn.startswith('CDX-') else 'deepseek')),
                'ts': str(rec.get('ts') or '')[:19].replace('T', ' '),
                'model': str(rec.get('model') or ''),
                'status': str(rec.get('status') or ''),
                'elapsed_sec': rec.get('elapsed_sec'),
                'cost_label': str(rec.get('cost_label') or ''),
                'handoff': str(rec.get('handoff') or ''),
                'verify_passed': rec.get('verify_passed'),
                'turns_used': rec.get('turns_used'),
                'ticket': os.path.basename(tkt.replace('\\', '/')) if tkt else '',
                'touched_files': (rec.get('touched_files') or [])[:12],
            })
            if len(dev_runs) >= 12:
                break

    # 5b. 统一多 Agent 调度遥测（_dispatch/agent_telemetry.json）
    tel_raw = read_json_safe(os.path.join(root, '_dispatch', 'agent_telemetry.json'), {})
    tel_agents = {}
    if isinstance(tel_raw, dict) and isinstance(tel_raw.get('agents'), dict):
        for aid, slot in tel_raw['agents'].items():
            if not isinstance(slot, dict):
                continue
            tel_agents[str(aid)] = {
                'name': str(slot.get('name') or aid),
                'role': str(slot.get('role') or ''),
                'default_model': str(slot.get('default_model') or ''),
                'available_models': [str(m) for m in (slot.get('available_models') or [])][:8],
                'status': str(slot.get('status') or 'IDLE'),
                'last_model': str(slot.get('last_model') or slot.get('default_model') or ''),
                'last_project': str(slot.get('last_project') or ''),
                'last_ticket': str(slot.get('last_ticket') or ''),
                'last_elapsed_sec': slot.get('last_elapsed_sec'),
                'last_cost_label': str(slot.get('last_cost_label') or ''),
                'last_status': str(slot.get('last_status') or ''),
                'last_run_at': str(slot.get('last_run_at') or '')[:19].replace('T', ' '),
                'total_runs': int(slot.get('total_runs') or 0),
            }
    tel_runs = []
    if isinstance(tel_raw, dict) and isinstance(tel_raw.get('runs'), list):
        for r in tel_raw['runs'][:25]:
            if not isinstance(r, dict):
                continue
            tel_runs.append({
                'run_id': str(r.get('run_id') or ''),
                'agent_id': str(r.get('agent_id') or ''),
                'agent_role': str(r.get('agent_role') or ''),
                'model': str(r.get('model') or ''),
                'project_id': str(r.get('project_id') or ''),
                'project_path': str(r.get('project_path') or ''),
                'ticket': str(r.get('ticket') or ''),
                'handoff': str(r.get('handoff') or ''),
                'status': str(r.get('status') or ''),
                'started_at': str(r.get('started_at') or '')[:19].replace('T', ' '),
                'finished_at': str(r.get('finished_at') or '')[:19].replace('T', ' '),
                'elapsed_sec': r.get('elapsed_sec'),
                'cost_label': str(r.get('cost_label') or ''),
                'touched_files': (r.get('touched_files') or [])[:12],
                'verify_passed': r.get('verify_passed'),
                'summary': str(r.get('summary') or '')[:180],
            })
    agent_telemetry_data = {
        'updated_at': str(tel_raw.get('updated_at') or '')[:19].replace('T', ' ') if isinstance(tel_raw, dict) else '',
        'agents': tel_agents,
        'runs': tel_runs,
        'budget': tel_raw.get('budget') if isinstance(tel_raw, dict) and isinstance(tel_raw.get('budget'), dict) else {},
    }

    # 5c. SYN-01 任务治理踩坑规则库（_dispatch/lessons_registry.json 只读摘要）
    lessons_raw = read_json_safe(os.path.join(root, '_dispatch', 'lessons_registry.json'), [])
    lessons_list = [x for x in (lessons_raw if isinstance(lessons_raw, list) else []) if isinstance(x, dict)]
    active_lessons = [x for x in lessons_list if str(x.get('status') or 'ACTIVE') == 'ACTIVE']
    sev_rank = {'P0': 0, 'P1': 1, 'P2': 2}
    active_lessons.sort(key=lambda x: (sev_rank.get(str(x.get('severity') or 'P2'), 9), -int(x.get('hit_count') or 1)))
    gov_summary = {
        'total': len(lessons_list),
        'active': len(active_lessons),
        'p0_count': sum(1 for x in active_lessons if x.get('severity') == 'P0'),
        'promoted': sum(1 for x in lessons_list if x.get('status') == 'PROMOTED_TO_MEMORY'),
        'recent': [
            {
                'lesson_id': str(x.get('lesson_id') or ''),
                'project': str(x.get('project') or ''),
                'category': str(x.get('category') or ''),
                'severity': str(x.get('severity') or 'P2'),
                'symptom': str(x.get('symptom') or '')[:200],
                'root_cause': str(x.get('root_cause') or '')[:240],
                'guard_rule': str(x.get('guard_rule') or '')[:240],
                'regression_check': str(x.get('regression_check') or '')[:200],
                'source_ticket': str(x.get('source_ticket') or '')[:60],
                'hit_count': int(x.get('hit_count') or 1),
                'status': str(x.get('status') or 'ACTIVE'),
            }
            for x in active_lessons[:30]
        ],
    }

    # 5d. SYN-03 多 Agent 并行运行时槽位与按项目出账（_dispatch/runtime_ledger.json 只读）
    led_raw = read_json_safe(os.path.join(root, '_dispatch', 'runtime_ledger.json'), {})
    runtime_ledger = {
        'updated_at': str(led_raw.get('updated_at') or '')[:19].replace('T', ' ') if isinstance(led_raw, dict) else '',
        'parallel_slots': led_raw.get('parallel_slots') if isinstance(led_raw, dict) and isinstance(led_raw.get('parallel_slots'), dict) else {'used': 0, 'max': 2, 'available': 2, 'status': 'OK'},
        'workers': (led_raw.get('workers') or [])[:6] if isinstance(led_raw, dict) and isinstance(led_raw.get('workers'), list) else [],
        'ledger_by_project': (led_raw.get('ledger_by_project') or [])[:10] if isinstance(led_raw, dict) and isinstance(led_raw.get('ledger_by_project'), list) else [],
        'summary': led_raw.get('summary') if isinstance(led_raw, dict) and isinstance(led_raw.get('summary'), dict) else {'active_workers': 0, 'idle_warnings': 0, 'total_tracked_runs': 0, 'total_est_cost_cny': 0.0},
    }

    # 6. 沉睡点子孵化池摘要（强制按 score 降序 + created_at 倒序排列）
    backlog_raw = read_json_safe(os.path.join(root, '_dispatch', 'idea_backlog.json'), {})
    b_items = backlog_raw.get('items') if isinstance(backlog_raw, dict) else []
    b_items = [x for x in (b_items if isinstance(b_items, list) else []) if isinstance(x, dict)]
    b_items.sort(key=lambda x: (int(x.get('score') or 0), str(x.get('created_at') or '')), reverse=True)
    sleeping_cnt = sum(1 for x in b_items if x.get('status') == 'SLEEPING')
    promoted_cnt = sum(1 for x in b_items if x.get('status') == 'PROMOTED')

    return {
        'pending_inbox_events': {'count': len(evt_items), 'items': evt_items[:10]},
        'inbox_links_summary': {'total': len(links_arr), 'done': links_done, 'pending': links_pend},
        'feasibility_reports': reports,
        'pending_new_kb': pending_new_kb,
        'dev_runs': dev_runs,
        'agent_telemetry': agent_telemetry_data,
        'new_api': read_new_api_stats(),
        'governance': gov_summary,
        'runtime_ledger': runtime_ledger,
        'auto_research': get_auto_research_summary(),
        'canvas_research': get_reconciled_research_status(root),
        'idea_backlog': {
            'total': len(b_items),
            'sleeping': sleeping_cnt,
            'promoted': promoted_cnt,
            'updated_at': str(backlog_raw.get('updated_at') or '') if isinstance(backlog_raw, dict) else '',
            'items': [
                {
                    'idea_id': str(x.get('idea_id') or ''),
                    'title': str(x.get('title') or ''),
                    'pitch': str(x.get('pitch') or ''),
                    'mvp_effort': str(x.get('mvp_effort') or ''),
                    'domain': str(x.get('domain') or ''),
                    'source_kb_id': str(x.get('source_kb_id') or ''),
                    'source_title': str(x.get('source_title') or ''),
                    'source_url': str(x.get('source_url') or ''),
                    'status': str(x.get('status') or 'SLEEPING'),
                    'created_at': str(x.get('created_at') or ''),
                    'last_reviewed_at': str(x.get('last_reviewed_at') or ''),
                    'snooze_until': str(x.get('snooze_until') or ''),
                    'review_notes': str(x.get('review_notes') or ''),
                    'score': int(x.get('score')) if isinstance(x.get('score'), (int, float)) else 0,
                    'fit_category': str(x.get('fit_category') or '待评估'),
                    'target_project': str(x.get('target_project') or ''),
                    'monetization_fit': str(x.get('monetization_fit') or '待评估'),
                    'monetization_note': str(x.get('monetization_note') or ''),
                    'recommended_form': str(x.get('recommended_form') or ''),
                    'eval_reason': str(x.get('eval_reason') or ''),
                    'evaluated_at': str(x.get('evaluated_at') or ''),
                    'evaluated_model': str(x.get('evaluated_model') or ''),
                    'synergy_links': x.get('synergy_links') if isinstance(x.get('synergy_links'), list) else [],
                }
                for x in b_items
            ],
            'synergy_groups': backlog_raw.get('synergy_groups') if isinstance(backlog_raw, dict) and isinstance(backlog_raw.get('synergy_groups'), list) else [],
        },
    }


def read_kb_list(root):
    cat = read_json_safe(os.path.join(root, 'KnowledgeBase', 'kb_catalog.json'), {})
    docs = cat.get('documents') or []
    out = []
    for d in docs:
        if not isinstance(d, dict) or not d.get('kb_id'):
            continue
        out.append({
            'kb_id': str(d.get('kb_id') or ''),
            'title': str(d.get('title') or ''),
            'category': str(d.get('category') or '_root'),
            'updated_at': str(d.get('updated_at') or ''),
            'summary': str(d.get('summary') or ''),
            'source_url': str(d.get('source_url') or ''),
            'platform': str(d.get('platform') or ''),
            'keywords': (d.get('keywords') or [])[:12],
        })
    out.sort(key=lambda x: (x['updated_at'], x['kb_id']), reverse=True)
    return {'total': len(out), 'rebuilt_at': str(cat.get('rebuilt_at') or ''), 'documents': out}


def read_kb_document(root, kb_id):
    kb_id = str(kb_id or '').strip()
    if not re.match(r'^KB-[0-9]{2}-[0-9]{3}$', kb_id):
        return None, '非法的 kb_id 格式'
    kb_root = os.path.realpath(os.path.join(root, 'KnowledgeBase'))
    formal_root = os.path.realpath(os.path.join(kb_root, '00_正式库'))
    cat = read_json_safe(os.path.join(kb_root, 'kb_catalog.json'), {})
    doc = next((d for d in (cat.get('documents') or []) if isinstance(d, dict) and d.get('kb_id') == kb_id), None)
    if not doc:
        return None, f'未找到知识库条目: {kb_id}'
    rel = str(doc.get('md_rel_path') or '').replace('\\', '/').lstrip('/')
    target = os.path.realpath(os.path.join(kb_root, rel))
    if not (target.startswith(formal_root + os.sep) and target.lower().endswith('.md') and os.path.isfile(target)):
        return None, '文档路径校验失败或文件不存在'
    try:
        with open(target, 'r', encoding='utf-8', errors='replace') as f:
            raw = f.read(300000)
    except OSError as e:
        return None, f'读取原文失败: {e}'
    # 剥离顶部 YAML frontmatter 以便前端清爽展示正文
    body = re.sub(r'^---\r?\n.*?\r?\n---\r?\n?', '', raw, count=1, flags=re.S)
    # 将相对路径的正式库关键帧图 ../assets/... 改写为受鉴权保护的 /api/kb/asset 路由
    body = re.sub(
        r'!\[([^\]]*)\]\((?:\.\./)+assets/([A-Za-z0-9_./-]+)\)',
        r'![\1](api/kb/asset?path=assets/\2)',
        body,
    )
    return {
        'kb_id': kb_id,
        'title': str(doc.get('title') or kb_id),
        'category': str(doc.get('category') or ''),
        'updated_at': str(doc.get('updated_at') or ''),
        'source_url': str(doc.get('source_url') or ''),
        'platform': str(doc.get('platform') or ''),
        'md_rel_path': rel,
        'markdown': body,
    }, None


def read_report_document(root, rel_name):
    rel_name = str(rel_name or '').replace('\\', '/').strip().lstrip('/')
    if not rel_name or '..' in rel_name or not rel_name.lower().endswith('.md'):
        return None, '非法的报告文件名'
    rep_root = os.path.realpath(os.path.join(root, '_dispatch', '01_可行性报告'))
    target = os.path.realpath(os.path.join(rep_root, rel_name))
    if not (target.startswith(rep_root + os.sep) and os.path.isfile(target)):
        return None, '报告不存在或超出只读目录范围'
    try:
        with open(target, 'r', encoding='utf-8', errors='replace') as f:
            raw = f.read(300000)
    except OSError as e:
        return None, f'读取报告失败: {e}'
    return {'name': rel_name, 'markdown': raw,
            'a2ui_surface': build_report_a2ui_surface(rel_name, raw)}, None


def parse_report_markdown_to_draft(md, rel_name='', title_hint=''):
    """纯确定性 Markdown 解析：将调研报告或秘书调研输出自动抽取为 4 步需求验证画布初稿（零编造、零耗时）。"""
    md = str(md or '')
    lines = md.splitlines()

    # 1. 提取标题
    title = title_hint or os.path.splitext(os.path.basename(rel_name or '需求调研'))[0]
    title = re.sub(r'^\d{4}-\d{2}-\d{2}_', '', title)
    for ln in lines[:12]:
        if ln.startswith('# '):
            title = ln[2:].strip()[:80]
            break

    # 2. 按 ## / ### 分段，便于按语义归类
    sections = []
    cur_h = '摘要'
    cur_buf = []
    for ln in lines:
        if re.match(r'^#{2,3}\s+', ln):
            if cur_buf:
                sections.append((cur_h, '\n'.join(cur_buf).strip()))
            cur_h = re.sub(r'^#{2,3}\s+', '', ln).strip()
            cur_buf = []
        else:
            cur_buf.append(ln)
    if cur_buf:
        sections.append((cur_h, '\n'.join(cur_buf).strip()))

    def _clean_bullets(txt, max_items=4, max_chars=420):
        out = []
        for raw_ln in txt.splitlines():
            s = raw_ln.strip()
            if not s or s.startswith('---') or re.match(r'^\|?[\s:-]+(\|[\s:-]+)+\|?$', s):
                continue
            s = re.sub(r'^[-*]\s+', '', s)
            s = re.sub(r'^\d+\.\s+', '', s)
            s = s.replace('**', '')
            if len(s) < 8:
                continue
            out.append(s)
            if len(out) >= max_items:
                break
        joined = '\n'.join(f'- {x}' for x in out)
        return joined[:max_chars]

    def _pick_sec(keywords):
        matched = []
        for h, body in sections:
            if any(k in h for k in keywords) and body:
                matched.append(body)
        return '\n'.join(matched)

    # 目标人群与渠道线索
    person_src = _pick_sec(('人群', '用户', '客户', '对象', '场景', '身份', '摘要', '结论', '痛点'))
    channels = sorted(set(re.findall(r'Reddit|TikTok|YouTube|小红书|知乎|B站|App Store|Google Play|GitHub|Twitter|X\b|Discord|微信公众号', md, re.I)))
    person_lines = _clean_bullets(person_src or md[:1500], max_items=2, max_chars=240)
    target_person = (f"来源报告识别渠道：{' / '.join(channels)}\n" if channels else '') + (person_lines or '请补充具体目标人群与聚集社区')

    # 高频问题 + 一手外部证据（优先抓抱怨/评论/数据/结论）
    prob_src = _pick_sec(('抱怨', '痛点', '问题', '频率', '需求', '核心结论', '结论摘要'))
    problem_desc = _clean_bullets(prob_src or md[:1800], max_items=3, max_chars=360)

    ev_src = _pick_sec(('抱怨', '评论', '证据', '代理指标', '实测', '数据', '结论摘要', '信息源', '差评', '留言'))
    ev_body = _clean_bullets(ev_src or md[:2200], max_items=5, max_chars=650)
    prefix = f"【引用调研报告：{rel_name}】\n" if rel_name else '【云端秘书 agent-primary 实时调研】\n'
    evidence_text = f"{prefix}{ev_body}"

    # 反方毒舌自检（优先抓局限/风险/反面/崩盘/为什么）
    red_src = _pick_sec(('风险', '局限', '反面', '崩', '为什么', '短板', '边界', '淘汰', '教训', '毒舌', '证伪'))
    red_team_notes = _clean_bullets(red_src, max_items=4, max_chars=450) or '请对照五道闸门复核：是否是一次性低频玩具？有无免费替代？是否分流 P0 主线？'

    # 推荐产品形态 & 0 代码实验 & 止损线
    form_src = _pick_sec(('形态', '建议', '启示', '商业', '方案', '对比', '最小'))
    recommended_form = ''
    m_form = re.search(r'(?:推荐形态|产品形态|形态 C|定位)[：:\s*]*([^\n。；;]{4,40})', form_src or md)
    if m_form:
        recommended_form = m_form.group(1).replace('*', '').strip()[:40]
    if not recommended_form:
        recommended_form = '待定（优先嵌入式轻量 Tab / 买断小工具）'

    exp_src = _pick_sec(('最小', '实验', '下一步', '启示', '建议', '做法', '落地'))
    zero_code_experiment = _clean_bullets(exp_src, max_items=3, max_chars=360) or '写代码前 7 天：在目标社区发帖验证痛点，收集至少 10 条真实回复或 3 人深度访谈。'

    kill_criteria = '7 天内无真实目标用户愿意试用/回复，或核心假设被一手反馈证伪，直接 KILL 不写代码。'
    m_kill = re.search(r'(?:止损|KILL|放弃)[^\n。；;]{0,6}[：:\s]*([^\n。]{8,80})', md)
    if m_kill:
        kill_criteria = m_kill.group(1).replace('*', '').strip()[:120]

    # 优先复用与 A2UI 卡片完全一致的显式拍板建议提取器，其次按负面信号初判（仅供参考，仍由管理员拍板）
    explicit_ver = extract_report_verdict(md)
    if explicit_ver:
        suggested = explicit_ver
    else:
        neg_hits = len(re.findall(r'1\.5\s*星|崩盘|一次性|低频|不推荐|淘汰|别订阅|套路|难赚钱|假需求', md))
        suggested = 'KILL' if neg_hits >= 3 else ('HOLD' if neg_hits >= 1 else 'GO')

    return {
        'ok': True,
        'report_name': rel_name,
        'title': title,
        'recommended_form': recommended_form,
        'target_person': target_person[:380],
        'problem_desc': problem_desc[:560],
        'evidence_text': evidence_text[:1400],
        'red_team_notes': red_team_notes[:760],
        'zero_code_experiment': zero_code_experiment[:560],
        'kill_criteria': kill_criteria[:360],
        'suggested_verdict': suggested,
    }


def extract_canvas_from_report(root, rel_name):
    """纯确定性 Markdown 解析：从 _dispatch/01_可行性报告/*.md 自动抽取 4 步需求验证画布初稿（零编造、零耗时）。"""
    rep, err = read_report_document(root, rel_name)
    if err:
        return None, err
    return parse_report_markdown_to_draft(rep['markdown'], rel_name=rel_name), None


def _remote_tasks_dirs(root):
    base = os.path.join(root, '_dispatch', 'remote_tasks')
    return (
        os.path.join(base, 'inbox'),
        os.path.join(base, 'actions'),
        os.path.join(base, 'results'),
    )


def _check_remote_prompt_safety(prompt):
    for pat in REMOTE_FORBIDDEN_PATTERNS:
        if pat.search(prompt or ''):
            return f'安全红线拦截：指令命中禁用模式（{pat.pattern}），不允许远程派单。'
    return ''


def read_remote_tasks(root, limit=30):
    """合并读取 inbox / results / 待消费 actions，返回最近远程任务列表与状态计数。"""
    inbox_dir, actions_dir, results_dir = _remote_tasks_dirs(root)
    by_id = {}

    # 1. 先读 inbox 中待家里电脑拉取的新单
    if os.path.isdir(inbox_dir):
        for fn in sorted(os.listdir(inbox_dir)):
            if not (fn.startswith('RT-') and fn.endswith('.json')):
                continue
            item = read_json_safe(os.path.join(inbox_dir, fn), None)
            if not isinstance(item, dict):
                continue
            tid = str(item.get('task_id') or fn[:-5]).strip()
            if not tid:
                continue
            by_id[tid] = {
                'task_id': tid,
                'prompt': str(item.get('prompt') or ''),
                'project_hint': str(item.get('project_hint') or ''),
                'project_id': str(item.get('project_hint') or ''),
                'project_name': '',
                'status': 'QUEUED',
                'policy': str(item.get('policy') or 'A'),
                'plan': {},
                'execution': {
                    'executor': 'pending_poll',
                    'output_summary': '已入队云端，等待家里电脑 3 分钟内自动接单并按公式路由执行。',
                },
                'created_at': str(item.get('created_at') or ''),
                'updated_at': str(item.get('created_at') or ''),
                'pending_action': None,
            }

    # 2. 用家里电脑回推的 results 覆盖（包含最新状态、路由公式与执行结果）
    if os.path.isdir(results_dir):
        for fn in sorted(os.listdir(results_dir)):
            if not (fn.startswith('RT-') and fn.endswith('.json')):
                continue
            item = read_json_safe(os.path.join(results_dir, fn), None)
            if not isinstance(item, dict):
                continue
            tid = str(item.get('task_id') or fn[:-5]).strip()
            if not tid:
                continue
            rec = dict(item)
            rec['task_id'] = tid
            rec.setdefault('policy', 'A')
            rec.setdefault('plan', {})
            rec.setdefault('execution', {})
            rec['pending_action'] = None
            by_id[tid] = rec

    # 3. 叠加尚未被家里电脑拉走的云端操作回执（APPROVE_PLAN / CANCEL / ACCEPT）
    if os.path.isdir(actions_dir):
        for fn in sorted(os.listdir(actions_dir)):
            if not (fn.startswith('ACT-') and fn.endswith('.json')):
                continue
            act = read_json_safe(os.path.join(actions_dir, fn), None)
            if not isinstance(act, dict):
                continue
            tid = str(act.get('task_id') or '').strip()
            if tid in by_id:
                by_id[tid]['pending_action'] = {
                    'action': str(act.get('action') or '').upper(),
                    'note': str(act.get('note') or ''),
                    'created_at': str(act.get('created_at') or ''),
                }

    items = list(by_id.values())
    items.sort(key=lambda x: (str(x.get('updated_at') or ''), str(x.get('created_at') or ''), str(x.get('task_id') or '')), reverse=True)
    items = items[:limit]

    counts = {
        'total': len(by_id),
        'queued': 0,
        'running': 0,
        'plan_pending': 0,
        'wait_acceptance': 0,
        'accepted': 0,
        'failed': 0,
    }
    for it in by_id.values():
        st_u = str(it.get('status') or '').upper()
        pa_u = str((it.get('pending_action') or {}).get('action') or '').upper()
        if pa_u == 'ACCEPT':
            counts['accepted'] += 1
        elif pa_u == 'CANCEL':
            continue
        elif st_u == 'QUEUED':
            counts['queued'] += 1
        elif st_u == 'RUNNING':
            counts['running'] += 1
        elif st_u == 'PLAN_PENDING_APPROVAL':
            counts['plan_pending'] += 1
        elif st_u == 'WAIT_USER_ACCEPTANCE':
            counts['wait_acceptance'] += 1
        elif st_u == 'ACCEPTED':
            counts['accepted'] += 1
        elif st_u in ('FAILED', 'BLOCKED'):
            counts['failed'] += 1

    # 可选项目列表（看板项目 + 常用活跃工作区项目）
    board = read_json_safe(os.path.join(root, '_dispatch', 'dispatch_board.json'), {})
    proj_opts = []
    seen_pids = set()
    for p in (board.get('projects') or []):
        if not isinstance(p, dict):
            continue
        pid = str(p.get('project_id') or '').strip()
        if pid and pid not in seen_pids:
            seen_pids.add(pid)
            proj_opts.append({'id': pid, 'label': f"{p.get('priority') or ''} · {p.get('name') or pid}".strip(' ·')})
    for pid, label in (
        ('academy_city_3d', '魔禁学园都市 3D 可交互地图'),
        ('epd_media', '墨白实验室 · 电子纸科普自媒体'),
        ('ui_asset_lib', 'UI 设计资产库'),
    ):
        if pid not in seen_pids:
            seen_pids.add(pid)
            proj_opts.append({'id': pid, 'label': label})

    return {
        'policy': 'A',
        'poll_interval_min': 3,
        'counts': counts,
        'projects': proj_opts,
        'items': items,
    }


def submit_remote_task(root, prompt, project_hint='', policy='A'):
    clean_prompt = str(prompt or '').strip()
    clean_hint = str(project_hint or '').strip()[:80]
    clean_policy = str(policy or 'A').strip().upper()
    if clean_policy not in ('A', 'B'):
        clean_policy = 'A'
    if not clean_prompt:
        return None, '请输入要派给家里电脑的任务描述'
    if len(clean_prompt) > 1500:
        return None, '单条任务描述上限 1500 字'
    bad = _check_remote_prompt_safety(clean_prompt)
    if bad:
        return None, bad

    inbox_dir, _, _ = _remote_tasks_dirs(root)
    os.makedirs(inbox_dir, exist_ok=True)
    tid = 'RT-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(2)
    rec = {
        'task_id': tid,
        'prompt': clean_prompt,
        'project_hint': clean_hint,
        'policy': clean_policy,
        'submitted_by': 'owner',
        'channel': 'web-workbench',
        'created_at': now_iso(),
    }
    atomic_write_json(os.path.join(inbox_dir, f'{tid}.json'), rec)
    return rec, None


def write_remote_task_action(root, task_id, action, note=''):
    tid = str(task_id or '').strip()
    act = str(action or '').strip().upper()
    clean_note = str(note or '').strip()[:240]
    if not REMOTE_TASK_ID_RE.match(tid):
        return None, f'非法的远程任务编号: {tid}'
    if act not in REMOTE_TASK_ACTIONS:
        return None, f'不支持的远程任务动作: {act}'
    _, actions_dir, _ = _remote_tasks_dirs(root)
    os.makedirs(actions_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    act_id = f'ACT-{tid}-{ts}-{secrets.token_hex(2)}'
    rec = {
        'action_id': act_id,
        'task_id': tid,
        'action': act,
        'note': clean_note,
        'by': 'owner',
        'channel': 'web-workbench',
        'created_at': now_iso(),
    }
    atomic_write_json(os.path.join(actions_dir, f'{act_id}.json'), rec)
    return rec, None


def collect_state(root):
    board = read_json_safe(os.path.join(root, '_dispatch', 'dispatch_board.json'), {
        'max_active_dev': 1, 'global_stop': False, 'projects': [], 'updated_at': ''
    })
    disk_pct = None
    try:
        du = shutil.disk_usage(root)
        disk_pct = round((du.used / du.total) * 100) if du.total else None
    except OSError:
        pass
    canvases_raw = read_json_safe(os.path.join(root, '_dispatch', 'demand_canvases.json'), {'items': []})
    canvases = canvases_raw.get('items') if isinstance(canvases_raw, dict) else []
    return {
        'server_time': now_iso(),
        'version': VERSION,
        'disk_used_pct': disk_pct,
        'board': board,
        'pending_edits': read_pending_edits(root),
        'audit_history': read_audit_history(root),
        'kb_stats': build_kb_stats(root),
        'queued_receipts': read_queued_receipts(root),
        'topology_meta': build_topology_meta(root),
        'demand_canvases': canvases[:30] if isinstance(canvases, list) else [],
        'remote_tasks': read_remote_tasks(root),
        'secretary_chat': {
            'enabled': bool(SECRETARY_EMBED_URL),
            'embed_url': SECRETARY_EMBED_URL,
            'label': '云端秘书 agent-primary（仅限个人通道）',
        },
    }


def _load_research_store():
    today = datetime.date.today().isoformat()
    base = {
        'state': 'idle', 'job_id': '', 'title': '', 'model': 'deepseek-v4.1-flash',
        'started_at': '', 'started_ts': 0, 'elapsed_sec': 0, 'report_name': '',
        'draft': None, 'summary': '', 'error': '', 'acked_job_id': '',
        'today_date': today, 'today_count': 0, 'daily_cap': CANVAS_RESEARCH_DAILY_CAP,
    }
    if os.path.isfile(CANVAS_RESEARCH_FILE):
        try:
            with open(CANVAS_RESEARCH_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                base.update(raw)
        except (OSError, json.JSONDecodeError):
            pass
    if base.get('today_date') != today:
        base['today_date'] = today
        base['today_count'] = 0
    base['daily_cap'] = CANVAS_RESEARCH_DAILY_CAP
    return base


def _save_research_store(st):
    tmp = CANVAS_RESEARCH_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CANVAS_RESEARCH_FILE)


def _make_research_report_name(title, started_at=''):
    day = str(started_at or '')[:10]
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', day):
        day = datetime.date.today().isoformat()
    safe_slug = re.sub(r'[^\w\u4e00-\u9fff-]+', '_', str(title or '')).strip('_')[:36] or '需求调研'
    return f'{day}_{safe_slug}_画布调研.md'


def _reconcile_research_state(root, st):
    """自愈检测：若之前超时或运行中，但目标报告文件已由容器落盘，自动翻转为 done 并抽取画布草稿。"""
    if not isinstance(st, dict):
        return st, False
    cur_state = st.get('state')
    if cur_state == 'running' and st.get('started_ts'):
        st['elapsed_sec'] = round(max(0.0, time.time() - float(st['started_ts'])), 1)
    if cur_state in ('running', 'error') and st.get('title'):
        cand = str(st.get('expected_report') or '') or _make_research_report_name(st.get('title'), st.get('started_at'))
        host_report = os.path.join(root, '_dispatch', '01_可行性报告', cand)
        if os.path.isfile(host_report):
            try:
                fstat = os.stat(host_report)
                started_ts = float(st.get('started_ts') or 0)
                if fstat.st_size >= 200 and (started_ts == 0 or fstat.st_mtime >= started_ts - 15):
                    draft, _ = extract_canvas_from_report(root, cand)
                    st['state'] = 'done'
                    st['report_name'] = cand
                    st['expected_report'] = cand
                    st['draft'] = draft
                    st['error'] = ''
                    if started_ts:
                        st['elapsed_sec'] = round(max(1.0, fstat.st_mtime - started_ts), 1)
                    if not st.get('summary'):
                        st['summary'] = f'已自动检测到云端报告落盘：{cand}（{max(1, fstat.st_size // 1024)} KB）'
                    return st, True
            except OSError:
                pass
    return st, False


def get_reconciled_research_status(root):
    with _RESEARCH_LOCK:
        st = _load_research_store()
        st, changed = _reconcile_research_state(root, st)
        if changed:
            _save_research_store(st)
        return dict(st)


_RESEARCH_LOCK = threading.Lock()
_AUTO_WORKER_ACTIVE = False


def _load_auto_research_queue():
    base = {'queued': [], 'running': None, 'completed_recent': [], 'seen_keys': {}}
    if os.path.isfile(AUTO_RESEARCH_QUEUE_FILE):
        try:
            with open(AUTO_RESEARCH_QUEUE_FILE, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                base.update(raw)
        except (OSError, json.JSONDecodeError):
            pass
    if not isinstance(base.get('queued'), list):
        base['queued'] = []
    if not isinstance(base.get('completed_recent'), list):
        base['completed_recent'] = []
    if not isinstance(base.get('seen_keys'), dict):
        base['seen_keys'] = {}
    return base


def _save_auto_research_queue(q):
    q['completed_recent'] = (q.get('completed_recent') or [])[:12]
    tmp = AUTO_RESEARCH_QUEUE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(q, f, ensure_ascii=False, indent=2)
    os.replace(tmp, AUTO_RESEARCH_QUEUE_FILE)


def get_auto_research_summary():
    with _RESEARCH_LOCK:
        st = _load_research_store()
        q = _load_auto_research_queue()
        return {
            'enabled': True,
            'today_count': int(st.get('today_count') or 0),
            'daily_cap': CANVAS_RESEARCH_DAILY_CAP,
            'dedupe_days': AUTO_RESEARCH_DEDUPE_DAYS,
            'running': q.get('running'),
            'queued_count': len(q.get('queued') or []),
            'queued': (q.get('queued') or [])[:6],
            'completed_recent': (q.get('completed_recent') or [])[:6],
        }


def enqueue_auto_research(root, dedupe_key, title, recommended_form='', target_person='', problem_desc='', idea_id='', source='PROMOTE_IDEA', model_id='deepseek-v4.1-flash', start_worker=True):
    """阶段 3-A：24h 云端 agent-primary 自动立项调研入队（带 7 天去重锁 + 每日 10 次共享熔断上限）。"""
    clean_key = re.sub(r'[^0-9A-Za-z_.:-]+', '_', str(dedupe_key or title).strip())[:80]
    clean_title = str(title or '').strip()[:100]
    if not clean_key or not clean_title:
        return {'enqueued': False, 'reason': 'EMPTY_TARGET'}
    now_ts = time.time()
    cutoff = now_ts - AUTO_RESEARCH_DEDUPE_DAYS * 86400
    with _RESEARCH_LOCK:
        st = _load_research_store()
        q = _load_auto_research_queue()
        # 清理过期去重锁
        q['seen_keys'] = {k: v for k, v in q['seen_keys'].items() if isinstance(v, (int, float)) and v >= cutoff}
        if clean_key in q['seen_keys']:
            return {'enqueued': False, 'reason': 'DEDUPE_LOCKED', 'key': clean_key}
        if any(item.get('dedupe_key') == clean_key for item in q['queued']):
            return {'enqueued': False, 'reason': 'ALREADY_QUEUED', 'key': clean_key}
        if isinstance(q.get('running'), dict) and q['running'].get('dedupe_key') == clean_key:
            return {'enqueued': False, 'reason': 'ALREADY_RUNNING', 'key': clean_key}
        if int(st.get('today_count') or 0) + len(q['queued']) >= CANVAS_RESEARCH_DAILY_CAP:
            return {'enqueued': False, 'reason': 'DAILY_CAP_REACHED', 'daily_cap': CANVAS_RESEARCH_DAILY_CAP}
        job = {
            'job_id': 'ARES-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(2),
            'dedupe_key': clean_key,
            'title': clean_title,
            'recommended_form': str(recommended_form or '')[:120],
            'target_person': str(target_person or '')[:300],
            'problem_desc': str(problem_desc or '')[:400],
            'idea_id': str(idea_id or '')[:80],
            'source': str(source or 'PROMOTE_IDEA')[:40],
            'model': model_id if model_id in SECRETARY_MODEL_IDS else 'deepseek-v4.1-flash',
            'enqueued_at': now_iso(),
        }
        q['queued'].append(job)
        q['seen_keys'][clean_key] = now_ts
        _save_auto_research_queue(q)
        need_start = start_worker and not _AUTO_WORKER_ACTIVE
    if need_start:
        _ensure_auto_research_worker(root)
    return {'enqueued': True, 'job_id': job['job_id'], 'queued_count': len(q['queued']), 'dedupe_key': clean_key}


def _ensure_auto_research_worker(root):
    global _AUTO_WORKER_ACTIVE
    with _RESEARCH_LOCK:
        if _AUTO_WORKER_ACTIVE:
            return
        _AUTO_WORKER_ACTIVE = True

    def _loop():
        global _AUTO_WORKER_ACTIVE
        try:
            while True:
                job = None
                with _RESEARCH_LOCK:
                    st = _load_research_store()
                    q = _load_auto_research_queue()
                    if not q['queued']:
                        q['running'] = None
                        _save_auto_research_queue(q)
                        break
                    # 若手动画布调研正在跑，稍等 5s 让路，不互相踩踏
                    if st.get('state') == 'running' and (time.time() - float(st.get('started_ts') or 0)) < 310:
                        wait_manual = True
                    else:
                        wait_manual = False
                        if int(st.get('today_count') or 0) >= CANVAS_RESEARCH_DAILY_CAP:
                            q['running'] = None
                            _save_auto_research_queue(q)
                            break
                        job = q['queued'].pop(0)
                        q['running'] = {**job, 'started_at': now_iso()}
                        st.update({
                            'state': 'running',
                            'job_id': job['job_id'],
                            'title': job['title'],
                            'model': job['model'],
                            'started_at': now_iso(),
                            'started_ts': time.time(),
                            'elapsed_sec': 0,
                            'report_name': '',
                            'draft': None,
                            'summary': '',
                            'error': '',
                            'today_count': int(st.get('today_count') or 0) + 1,
                        })
                        _save_research_store(st)
                        _save_auto_research_queue(q)
                if wait_manual:
                    time.sleep(5)
                    continue
                if job:
                    _run_canvas_research_bg(
                        root, job['job_id'], job['title'], job['recommended_form'],
                        job['target_person'], job['problem_desc'], job['idea_id'], job['model'],
                    )
                    with _RESEARCH_LOCK:
                        st_done = _load_research_store()
                        q2 = _load_auto_research_queue()
                        q2['running'] = None
                        q2['completed_recent'].insert(0, {
                            'job_id': job['job_id'],
                            'dedupe_key': job['dedupe_key'],
                            'title': job['title'],
                            'source': job['source'],
                            'model': job['model'],
                            'status': st_done.get('state', 'done'),
                            'report_name': st_done.get('report_name', ''),
                            'elapsed_sec': st_done.get('elapsed_sec', 0),
                            'finished_at': now_iso(),
                            'error': st_done.get('error', ''),
                        })
                        _save_auto_research_queue(q2)
        finally:
            with _RESEARCH_LOCK:
                _AUTO_WORKER_ACTIVE = False

    threading.Thread(target=_loop, daemon=True).start()


def _run_canvas_research_bg(root, job_id, title, recommended_form, target_person, problem_desc, idea_id, model_id):
    t0 = time.time()
    today = datetime.date.today().isoformat()
    rel_report = _make_research_report_name(title, today)
    container_report_path = f'/root/projects/_dispatch/01_可行性报告/{rel_report}'
    clean_model = model_id if model_id in SECRETARY_MODEL_IDS else 'deepseek-v4.1-flash'

    with _RESEARCH_LOCK:
        st0 = _load_research_store()
        if st0.get('job_id') == job_id:
            st0['expected_report'] = rel_report
            _save_research_store(st0)

    prompt_text = (
        f'你是云端情报与需求调研秘书（agent-primary）。当前日期：{today}。\n'
        f'请立即对以下选题执行「人—问题—产品」四步证伪调研，帮助决策者客观判断 GO / HOLD / KILL：\n'
        f'- 调研主题：{title}\n'
        f'- 拟采用形态：{recommended_form or "待定"}\n'
        f'- 关联点子 ID：{idea_id or "自由选题"}\n'
        f'- 已有线索（人群）：{target_person or "无"}\n'
        f'- 已有线索（问题）：{problem_desc or "无"}\n\n'
        '执行要求（必须严格遵守）：\n'
        '1. 使用联网搜索 + DataXAPI 确定性带预算脚本双通道取证（优先查真实社区吐槽、竞品 1–2 星差评、知乎/Reddit/YouTube/TikTok/GitHub 真实原话）：\n'
        '   `python3 /root/projects/2026-12-06_个人多Agent协同与本地知识库/tools/datax_research_fetch.py --query "<2-5词短关键词>" --platforms auto --budget 0.04 --with-comments --format md`\n'
        '   （严禁 LLM 自己循环直调 api.dataxapi.com；严禁编造任何未查到的数字或评论；查不到就明说「未查到」。）\n'
        '2. 必须把完整 Markdown 报告写入文件：' + container_report_path + '\n'
        '3. 严禁修改 dispatch_board.json，严禁运行 board_dispatcher.py，严禁触碰 isolated-peer 或 _private_self_only。\n'
        '4. 报告必须严格包含以下 5 个二级标题（方便工作台自动回填 4 步画布）：\n'
        f'# {title} — 需求验证画布调研报告\n'
        '## 1. 目标人群与聚集地\n'
        '## 2. 高频痛点与真实外部证据（差评/留言/数据）\n'
        '## 3. 反方毒舌证伪与风险红线（含 AI Native 交付形态判定：抽掉 AI 是否不成立？是否为意图驱动+确定性外壳？若不能做成 AI Native 必须明确写明原因）\n'
        '## 4. 7 天 0 代码小实验与 KILL 止损线\n'
        '## 5. 最终拍板建议（GO / HOLD / KILL）\n'
        '   （首行明确写：`最终建议：GO` 或 `最终建议：HOLD` 或 `最终建议：KILL`，并给 2 句理由）\n'
        '5. 写完文件后，直接把核心结论与上述 5 段要点精简输出在回复里。'
    )

    state_out = 'done'
    err_msg = ''
    draft = None
    summary = ''
    saved_report = ''
    try:
        cmd = [
            'sudo', '-n', 'docker', 'exec', '-i', '-w', '/root/projects', SECRETARY_CONTAINER,
            'codebuddy', '-p', '-', '-y',
            '--add-dir', '/root/projects',
            '--add-dir', '/root/.workbuddy',
            '--output-format', 'json',
        ]
        if clean_model:
            cmd.extend(['--model', clean_model])
        proc = subprocess.run(cmd, input=prompt_text.encode('utf-8'), capture_output=True, timeout=CANVAS_RESEARCH_TIMEOUT_SEC)
        out_str = proc.stdout.decode('utf-8', errors='replace')
        err_str = proc.stderr.decode('utf-8', errors='replace')
        if proc.returncode != 0 and not out_str.strip():
            state_out = 'error'
            err_msg = f'云端秘书调研失败 (rc={proc.returncode})：{(err_str or "无详情")[:320]}'
        else:
            reply_text, _ = _parse_codebuddy_json(out_str)
            summary = reply_text[:500]
            host_report = os.path.join(root, '_dispatch', '01_可行性报告', rel_report)
            if os.path.isfile(host_report):
                saved_report = rel_report
                draft, _ = extract_canvas_from_report(root, rel_report)
            else:
                draft = parse_report_markdown_to_draft(reply_text, rel_name='', title_hint=title)
            if isinstance(draft, dict) and idea_id:
                draft['idea_id'] = idea_id
    except subprocess.TimeoutExpired:
        host_report = os.path.join(root, '_dispatch', '01_可行性报告', rel_report)
        if os.path.isfile(host_report) and os.path.getsize(host_report) >= 200:
            saved_report = rel_report
            draft, _ = extract_canvas_from_report(root, rel_report)
            if isinstance(draft, dict) and idea_id:
                draft['idea_id'] = idea_id
            state_out = 'done'
            err_msg = ''
        else:
            state_out = 'error'
            err_msg = f'云端秘书调研等待超过 {CANVAS_RESEARCH_TIMEOUT_SEC}s（若后台稍后写完报告，刷新后将自动识别并恢复）。'
    except Exception as e:
        state_out = 'error'
        err_msg = f'调研调用异常：{e}'

    elapsed = round(time.time() - t0, 1)
    with _RESEARCH_LOCK:
        st = _load_research_store()
        if st.get('job_id') == job_id:
            st['state'] = state_out
            st['elapsed_sec'] = elapsed
            st['report_name'] = saved_report
            st['draft'] = draft
            st['summary'] = summary
            st['error'] = err_msg
            _save_research_store(st)


def assess_governance_task(files_count, coupling='medium', est_rounds=1, task_type='feature', batch_items=0, risk_level='low', task_title='', project_name=''):
    """SYN-01 任务派活复杂度评估（优先调用同仓库 governance/task_governance.py，云端无该目录时等价内置兜底）。"""
    proj_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        if proj_parent not in sys.path:
            sys.path.insert(0, proj_parent)
        from governance import task_governance as tg
        return tg.assess_task(
            files_count=int(files_count), coupling=str(coupling), est_rounds=int(est_rounds),
            task_type=str(task_type), batch_items=int(batch_items), risk_level=str(risk_level),
            task_title=str(task_title or ''), project_name=str(project_name or ''),
        )
    except ImportError:
        pass
    fc = int(files_count)
    er = int(est_rounds)
    bi = int(batch_items)
    if coupling not in ('low', 'medium', 'high') or task_type not in ('bugfix', 'feature', 'refactor', 'batch', 'research', 'ui') or risk_level not in ('low', 'medium', 'high'):
        raise ValueError('非法评估参数')
    if fc < 0 or er < 1 or bi < 0:
        raise ValueError('数值参数超界')
    parallel = False
    if task_type == 'research':
        mode, engine, model, effort, mult, spd = 'RESEARCH_ONLINE', 'wb_a_online_search', 'deepseek-v4.1-flash (联网)', 'medium', 0.6, '3.0x'
        reason = '调研分析类任务自动路由至云端 agent-primary 真实联网搜索执行，报告双端落盘。'
    elif task_type == 'batch' or bi >= 5:
        mode, engine, model, effort, mult, spd = 'DEEPSEEK_BATCH', 'deepseek_sub', 'deepseek-flash', 'none', 0.35, '4.0x'
        reason = '批处理或 >=5 条同类项，走 New-API + DeepSeek 1214 关思考最省钱高效。'
    elif 1 <= fc <= 2 and risk_level == 'low':
        mode, engine, model, effort, mult, spd = 'DIRECT_HUB', 'brain_hub', 'Antigravity', 'low', 1.0, '1.0x'
        reason = '仅涉及 1-2 个低风险文件，决策脑直改免派单开销。'
    else:
        parallel = fc >= 4 and coupling == 'low' and task_type in ('feature', 'refactor', 'ui')
        if parallel:
            mode, engine, mult, spd = 'PARALLEL_WORKTREE', 'codex_parallel', 2.4, '1.7x'
            reason = '涉及 >=4 个低耦合文件，可拆至独立 Worktree 并行（硬锁 2 槽保 5h 额度）。'
        else:
            mode, engine, mult, spd = 'CODEX_SOLO', 'codex_dev', 1.35, '1.0x'
            reason = '由单个 Codex CLI 保持上下文一致，避免并行合并冲突。'
        use_astra = (risk_level == 'high' and er >= 3) or (task_type == 'refactor' and fc >= 6)
        model = 'gpt-6.3-astra' if use_astra else 'gpt-6.2-sol'
        effort = 'high' if (use_astra or risk_level == 'high') else 'medium'
    review = risk_level == 'high' or fc >= 6 or parallel
    return {
        'mode': mode, 'recommended_engine': engine, 'recommended_model': model, 'recommended_effort': effort,
        'max_parallel': 2 if parallel else 1, 'token_multiplier': mult, 'estimated_speedup': spd,
        'needs_review_gate': review,
        'reasons': [reason, '本工单需要人工复核门禁。' if review else '本工单按自动测试验收即可。'],
    }


def _load_chat_store():
    if os.path.isfile(SECRETARY_CHAT_FILE):
        try:
            with open(SECRETARY_CHAT_FILE, 'r', encoding='utf-8') as f:
                d = json.load(f)
                if isinstance(d, dict):
                    d.setdefault('messages', [])
                    d.setdefault('session_id', '')
                    return d
        except (OSError, json.JSONDecodeError):
            pass
    return {'session_id': '', 'messages': []}


def _save_chat_store(store):
    store['messages'] = (store.get('messages') or [])[-80:]
    tmp = SECRETARY_CHAT_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SECRETARY_CHAT_FILE)


_RAW_CODEBUDDY_TRACE_MARKERS = (
    '"providerData"',
    '"conversationRequestId"',
    '"requestModelId"',
    '"traceId"',
    '"status": "completed"',
    '"type": "tool_result"',
    '"Stdout:',
)


def _extract_json_items_loose(text):
    """Best-effort extraction of top-level JSON objects/arrays from noisy or partially truncated output."""
    items = []
    # 1) Try standard full JSON parse
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        pass

    # 2) Try NDJSON lines
    for line in text.splitlines():
        s = line.strip()
        if not s or (s[0] not in '{['):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, list):
                items.extend(obj)
            elif isinstance(obj, dict):
                items.append(obj)
        except json.JSONDecodeError:
            pass
    if items:
        return items

    # 3) Fallback raw_decode scan across '{' boundaries (handles prefix noise or truncated tail of JSON array)
    dec = json.JSONDecoder()
    pos = 0
    n = len(text)
    while pos < n:
        idx = text.find('{', pos)
        if idx < 0:
            break
        try:
            obj, end = dec.raw_decode(text, idx)
            if isinstance(obj, dict):
                items.append(obj)
            pos = end
        except json.JSONDecodeError:
            pos = idx + 1
    return items


def _parse_codebuddy_json(raw_stdout):
    text = (raw_stdout or '').strip()
    if not text:
        return '', ''

    items = _extract_json_items_loose(text)
    session_id = ''
    reply_text = ''
    for item in items:
        if not isinstance(item, dict):
            continue
        sid = item.get('session_id') or item.get('sessionId')
        if sid:
            session_id = str(sid)
        if item.get('type') == 'result' and item.get('result'):
            reply_text = str(item['result']).strip()

    if not reply_text and items:
        chunks = []
        for item in items:
            if isinstance(item, dict) and item.get('type') == 'assistant':
                msg = item.get('message') or {}
                for blk in (msg.get('content') or []):
                    if isinstance(blk, dict) and blk.get('type') == 'text' and blk.get('text'):
                        chunks.append(str(blk['text']))
        reply_text = '\n'.join(chunks).strip()

    if reply_text:
        return reply_text, session_id

    # Never leak truncated raw codebuddy internal JSON traces into the chat UI
    if not session_id:
        m_sid = re.search(r'"session(?:_id|Id)"\s*:\s*"([0-9A-Za-z_-]{8,80})"', text)
        if m_sid:
            session_id = m_sid.group(1)

    looks_like_trace = (
        any(marker in text for marker in _RAW_CODEBUDDY_TRACE_MARKERS)
        or (text.startswith(('{', '[')) and '"type"' in text)
    )
    if looks_like_trace or items:
        return (
            '云端秘书本轮调用工具输出过长或中途截断，未返回最终文字结论（已拦截原始 JSON 日志防刷屏）。'
            '建议点击右上角「新会话」清空长上下文后重发，或直接通过「给家里电脑派活」发起联网调研。',
            session_id,
        )

    return text[-4000:], session_id


def _run_secretary_turn_bg(prompt_text, session_id, model_id=''):
    global _CHAT_BUSY
    t0 = time.time()
    reply = ''
    new_sid = session_id
    status = 'ok'
    clean_model = model_id if model_id in SECRETARY_MODEL_IDS else ''
    try:
        cmd = [
            'sudo', '-n', 'docker', 'exec', '-i', '-w', '/root/projects', SECRETARY_CONTAINER,
            'codebuddy', '-p', '-', '-y',
            '--add-dir', '/root/projects',
            '--add-dir', '/root/.workbuddy',
            '--output-format', 'json',
        ]
        if clean_model:
            cmd.extend(['--model', clean_model])
        if session_id and re.match(r'^[0-9A-Za-z_-]{8,80}$', session_id):
            cmd.extend(['--resume', session_id])
        proc = subprocess.run(
            cmd,
            input=prompt_text.encode('utf-8'),
            capture_output=True,
            timeout=300,
        )
        out_str = proc.stdout.decode('utf-8', errors='replace')
        err_str = proc.stderr.decode('utf-8', errors='replace')
        if not out_str.strip():
            status = 'error'
            low_err = err_str.lower()
            if 'authentication required' in low_err or '/login' in low_err or 'unauthorized' in low_err:
                reply = (
                    '云端秘书 agent-primary 登录态已过期，无法调用模型。'
                    '请先打开云端 WorkBuddy Web 页面重新扫码登录（或在容器内执行 codebuddy /login），'
                    f'完成后再重发消息。（原始提示：{err_str.strip()[:200]}）'
                )
            else:
                reply = f'云端秘书未返回正文 (rc={proc.returncode})：{(err_str.strip() or "无错误详情")[:400]}'
        else:
            reply, got_sid = _parse_codebuddy_json(out_str)
            if got_sid:
                new_sid = got_sid
            if not reply.strip() and err_str.strip():
                status = 'error'
                reply = f'云端秘书返回异常：{err_str.strip()[:400]}'
    except subprocess.TimeoutExpired:
        status = 'error'
        reply = '云端秘书处理超过 5 分钟（可能在跑深度调研，结果文件可能已生成，请稍后刷新调研报告列表查看）。'
    except Exception as e:
        status = 'error'
        reply = f'调起云端秘书异常：{e}'
    elapsed = round(time.time() - t0, 1)
    with _CHAT_LOCK:
        store = _load_chat_store()
        if new_sid:
            store['session_id'] = new_sid
        store['messages'].append({
            'id': 'msg-' + secrets.token_hex(4),
            'role': 'assistant',
            'text': reply,
            'model': clean_model or '容器默认',
            'ts': now_iso(),
            'elapsed_sec': elapsed,
            'status': status,
        })
        _save_chat_store(store)
        _CHAT_BUSY = False


URL_EXTRACT_RE = re.compile(r'https?://[^\s<>"\'`\]\)}]+', re.I)


def detect_inbox_platform(url):
    low = (url or '').lower()
    if 'bilibili.com' in low or 'b23.tv' in low:
        return 'bilibili'
    if 'mp.weixin.qq.com' in low:
        return 'wechat'
    if 'xiaohongshu.com' in low or 'xhslink.com' in low:
        return 'xiaohongshu'
    if 'zhihu.com' in low:
        return 'zhihu'
    if 'github.com' in low:
        return 'github'
    if 'youtube.com' in low or 'youtu.be' in low:
        return 'youtube'
    return 'web'


def submit_inbox_link(root, raw_text, note=''):
    """0.1 秒确定性直写入库事件 JSON（绕过云端秘书 LLM，零成本、零超时）。"""
    raw = str(raw_text or '').strip()
    extra_note = str(note or '').strip()
    if not raw:
        return None, '请粘贴包含 http:// 或 https:// 的链接或分享文案'
    if len(raw) > 2000:
        return None, '输入内容过长（上限 2000 字）'
    m = URL_EXTRACT_RE.search(raw)
    if not m:
        return None, '未识别到有效链接（需包含 http:// 或 https://）'
    url = m.group(0).rstrip('.,;，。；！!？?')
    leftover = (raw.replace(m.group(0), ' ').strip())
    merged_note = ' | '.join(x for x in (extra_note, leftover) if x)[:600]
    platform = detect_inbox_platform(url)

    inbox_dir = os.path.join(root, '_dispatch', 'inbox_events', 'agent-primary')
    try:
        os.makedirs(inbox_dir, exist_ok=True)
    except OSError as e:
        return None, f'创建入库队列目录失败：{e}'
    ts_name = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    fname = f'{ts_name}_{secrets.token_hex(4)}.json'
    rec = {
        'url': url,
        'platform': platform,
        'source_client': 'web-workbench',
        'note': merged_note,
        'submitted_at': now_iso(),
    }
    try:
        atomic_write_json(os.path.join(inbox_dir, fname), rec)
    except OSError as e:
        return None, f'写入入库队列失败（目录权限异常）：{e}'
    return {'file': fname, **rec}, None


def write_receipt(root, payload):
    approvals_dir = os.path.join(root, '_dispatch', 'approvals', 'web-workbench')
    os.makedirs(approvals_dir, exist_ok=True)
    app_id = 'APP-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + secrets.token_hex(2)
    rec = dict(payload)
    rec['approval_id'] = app_id
    rec['approved_by'] = 'owner'
    rec['channel'] = 'web-workbench'
    rec['approved_at'] = now_iso()
    out_path = os.path.join(approvals_dir, f'{app_id}.json')
    atomic_write_json(out_path, rec)
    return rec


def is_mobile_ua(ua):
    ua = (ua or '').lower()
    return any(k in ua for k in ('iphone', 'android', 'mobile', 'harmonyos', 'micromessenger'))


class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = f'WBWorkbench/{VERSION}'

    def log_message(self, fmt, *args):
        sys.stdout.write(f'[{now_iso()}] {self.client_address[0]} {fmt % args}\n')
        sys.stdout.flush()

    def client_ip(self):
        xf = self.headers.get('X-Real-IP') or self.headers.get('X-Forwarded-For') or ''
        return xf.split(',')[0].strip() if xf else self.client_address[0]

    def is_https(self):
        return (self.headers.get('X-Forwarded-Proto') or '').lower() == 'https'

    def is_authed(self):
        if not AUTH_TOKEN:
            return False
        auth = self.headers.get('Authorization', '')
        if auth.startswith('Bearer ') and hmac.compare_digest(auth[7:].strip(), AUTH_TOKEN):
            return True
        raw_cookie = self.headers.get('Cookie', '')
        if raw_cookie:
            c = SimpleCookie()
            try:
                c.load(raw_cookie)
                if COOKIE_NAME in c and verify_session(c[COOKIE_NAME].value):
                    return True
            except Exception:
                pass
        return False

    def send_json(self, code, data, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_static(self, filename, content_type):
        path = os.path.join(STATIC_DIR, filename)
        if not os.path.isfile(path):
            self.send_json(404, {'error': f'file not found: {filename}'})
            return
        with open(path, 'rb') as f:
            body = f.read()
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Frame-Options', 'SAMEORIGIN')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return None
        if length <= 0 or length > 256 * 1024:
            return None
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode('utf-8'))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == '/api/health':
            self.send_json(200, {'ok': True, 'service': 'wb-workbench', 'version': VERSION})
            return
        if path in PUBLIC_STATIC:
            self.send_static(path[1:], PUBLIC_STATIC[path])
            return

        if path.startswith('/api/'):
            if not self.is_authed():
                self.send_json(401, {'error': '未登录或会话已失效，请重新验证口令'})
                return
            if path == '/api/state':
                self.send_json(200, collect_state(self.server.data_root))
                return
            if path == '/api/remote-tasks':
                self.send_json(200, {'ok': True, **read_remote_tasks(self.server.data_root)})
                return
            if path == '/api/kb/list':
                self.send_json(200, read_kb_list(self.server.data_root))
                return
            if path == '/api/kb/asset':
                rel_p = (qs.get('path', [''])[0] or '').replace('\\', '/').strip().lstrip('/')
                if not re.fullmatch(r'assets/KB-[0-9]{2}-[0-9]{3}/[A-Za-z0-9_.-]+\.(?:webp|png|jpg|jpeg)', rel_p, re.I):
                    self.send_json(400, {'error': '非法的资源路径'})
                    return
                assets_root = os.path.realpath(os.path.join(self.server.data_root, 'KnowledgeBase', '00_正式库', 'assets'))
                target = os.path.realpath(os.path.join(self.server.data_root, 'KnowledgeBase', '00_正式库', rel_p))
                if not (target.startswith(assets_root + os.sep) and os.path.isfile(target)):
                    self.send_json(404, {'error': '图片资源不存在'})
                    return
                ext = os.path.splitext(target)[1].lower()
                ctype = {'.webp': 'image/webp', '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg'}[ext]
                try:
                    with open(target, 'rb') as f:
                        raw_img = f.read()
                except OSError:
                    self.send_json(500, {'error': '读取图片失败'})
                    return
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(raw_img)))
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(raw_img)
                return
            if path == '/api/kb/doc':
                kb_id = (qs.get('id', [''])[0] or '').strip()
                doc, err = read_kb_document(self.server.data_root, kb_id)
                if err:
                    self.send_json(404, {'error': err})
                else:
                    self.send_json(200, doc)
                return
            if path == '/api/report':
                name = (qs.get('name', [''])[0] or '').strip()
                rep, err = read_report_document(self.server.data_root, name)
                if err:
                    self.send_json(404, {'error': err})
                else:
                    self.send_json(200, rep)
                return
            if path == '/api/canvas/extract-from-report':
                name = (qs.get('name', [''])[0] or '').strip()
                draft, err = extract_canvas_from_report(self.server.data_root, name)
                if err:
                    self.send_json(404, {'error': err})
                else:
                    self.send_json(200, draft)
                return
            if path == '/api/canvas/research-status':
                st = get_reconciled_research_status(self.server.data_root)
                self.send_json(200, {'ok': True, **st})
                return
            if path == '/api/secretary/messages':
                with _CHAT_LOCK:
                    store = _load_chat_store()
                    busy = _CHAT_BUSY
                messages = []
                for message in store.get('messages') or []:
                    if not isinstance(message, dict):
                        continue
                    if message.get('role') == 'assistant':
                        markdown, surfaces = extract_a2ui_from_text(str(message.get('text') or ''))
                        message = {**message, 'text': markdown, 'a2ui_surfaces': surfaces}
                    messages.append(message)
                self.send_json(200, {
                    'ok': True,
                    'busy': busy,
                    'session_id': store.get('session_id', ''),
                    'selected_model': store.get('selected_model', ''),
                    'models': SECRETARY_MODELS,
                    'messages': messages,
                })
                return
            self.send_json(404, {'error': 'unknown api endpoint'})
            return

        if not self.is_authed():
            self.send_static('login.html', 'text/html; charset=utf-8')
            return

        view = (qs.get('view', [''])[0] or '').lower()
        if path == '/mobile' or view == 'mobile' or (path in ('/', '') and view != 'desktop' and is_mobile_ua(self.headers.get('User-Agent'))):
            self.send_static('mobile.html', 'text/html; charset=utf-8')
        else:
            self.send_static('desktop.html', 'text/html; charset=utf-8')

    def do_POST(self):
        path = urlparse(self.path).path

        if path == '/api/login':
            ip = self.client_ip()
            ok_rl, wait_sec = check_rate_limit(ip)
            if not ok_rl:
                self.send_json(429, {'error': f'尝试过多，请 {wait_sec} 秒后再试'})
                return
            body = self.read_json_body() or {}
            token = str(body.get('token') or '').strip()
            if not AUTH_TOKEN or not hmac.compare_digest(token, AUTH_TOKEN):
                record_login_failure(ip)
                self.send_json(401, {'error': '访问口令错误'})
                return
            clear_login_failure(ip)
            exp = int(time.time()) + SESSION_TTL_SEC
            cookie_val = sign_session(exp)
            sec_flag = '; Secure' if self.is_https() else ''
            cookie_hdr = f'{COOKIE_NAME}={cookie_val}; Path={COOKIE_PATH}; Max-Age={SESSION_TTL_SEC}; HttpOnly; SameSite=Lax{sec_flag}'
            self.send_json(200, {'ok': True}, extra_headers=[('Set-Cookie', cookie_hdr)])
            return

        if path == '/api/logout':
            sec_flag = '; Secure' if self.is_https() else ''
            self.send_json(200, {'ok': True}, extra_headers=[
                ('Set-Cookie', f'{COOKIE_NAME}=; Path={COOKIE_PATH}; Max-Age=0; HttpOnly; SameSite=Lax{sec_flag}')
            ])
            return

        if not self.is_authed():
            self.send_json(401, {'error': '未登录或会话已失效'})
            return

        body = self.read_json_body()
        if body is None:
            self.send_json(400, {'error': '无效 JSON 请求体'})
            return

        root = self.server.data_root

        if path == '/api/a2ui/validate':
            if not isinstance(body.get('surface'), dict):
                self.send_json(400, {'error': 'surface 必须为 JSON 对象'})
                return
            self.send_json(200, sanitize_a2ui_surface(body['surface']))
            return

        if path == '/api/inbox/submit':
            rec, err = submit_inbox_link(
                root,
                raw_text=body.get('url') or body.get('text') or '',
                note=body.get('note', ''),
            )
            if err:
                self.send_json(400, {'error': err})
                return
            self.send_json(200, {'ok': True, 'event': rec})
            return

        if path == '/api/remote-tasks/submit':
            rec, err = submit_remote_task(
                root,
                prompt=body.get('prompt'),
                project_hint=body.get('project_hint', ''),
                policy=body.get('policy', 'A'),
            )
            if err:
                self.send_json(400, {'error': err})
                return
            self.send_json(200, {'ok': True, 'task': rec, 'remote_tasks': read_remote_tasks(root)})
            return

        if path == '/api/remote-tasks/action':
            rec, err = write_remote_task_action(
                root,
                task_id=body.get('task_id'),
                action=body.get('action'),
                note=body.get('note', ''),
            )
            if err:
                self.send_json(400, {'error': err})
                return
            self.send_json(200, {'ok': True, 'action_receipt': rec, 'remote_tasks': read_remote_tasks(root)})
            return

        if path == '/api/receipts/kb-edit':
            decision = str(body.get('decision') or '').strip().upper()
            edit_ids = body.get('edit_ids')
            note = str(body.get('note') or '').strip()[:200]
            if decision not in ('APPROVE', 'REJECT'):
                self.send_json(400, {'error': 'decision 必须为 APPROVE 或 REJECT'})
                return
            if not isinstance(edit_ids, list) or not edit_ids:
                self.send_json(400, {'error': 'edit_ids 必须是非空列表'})
                return
            pending_map = {e['id']: e for e in read_pending_edits(root)}
            clean_ids = []
            diff_hashes = {}
            for eid in edit_ids:
                eid = str(eid).strip()
                if not EDIT_ID_RE.match(eid) or eid not in pending_map:
                    self.send_json(400, {'error': f'待批修改不存在或已处理: {eid}'})
                    return
                clean_ids.append(eid)
                if pending_map[eid].get('diff_sha256'):
                    diff_hashes[eid] = pending_map[eid]['diff_sha256'][:16]
            rec = write_receipt(root, {
                'kind': 'KB_EDIT',
                'decision': decision,
                'edit_ids': clean_ids,
                'diff_hashes': diff_hashes,
                'note': note or f'Owner 通过云端审批工作台签发 {decision}',
            })
            self.send_json(200, {'ok': True, 'receipt': rec})
            return

        if path == '/api/receipts/kb-rollback':
            eid = str(body.get('edit_id') or '').strip()
            note = str(body.get('note') or '').strip()[:200]
            if not EDIT_ID_RE.match(eid):
                self.send_json(400, {'error': f'非法提案编号: {eid}'})
                return
            rec = write_receipt(root, {
                'kind': 'KB_ROLLBACK',
                'decision': 'ROLLBACK',
                'edit_ids': [eid],
                'note': note or f'Owner 通过云端审批工作台申请回滚 {eid}',
            })
            self.send_json(200, {'ok': True, 'receipt': rec})
            return

        if path == '/api/receipts/project-decision':
            pid = str(body.get('project_id') or '').strip()
            action = str(body.get('action') or '').strip().upper()
            note = str(body.get('note') or '').strip()[:240]
            if action not in PROJECT_TRANSITIONS:
                self.send_json(400, {'error': f'不支持的项目动作: {action}'})
                return
            board = read_json_safe(os.path.join(root, '_dispatch', 'dispatch_board.json'), {})
            proj = next((p for p in board.get('projects', []) if p.get('project_id') == pid), None)
            if not proj:
                self.send_json(404, {'error': f'项目不存在: {pid}'})
                return
            allowed_src, target_status = PROJECT_TRANSITIONS[action]
            if proj.get('status') not in allowed_src:
                self.send_json(400, {'error': f'项目当前状态 {proj.get("status")} 不允许执行 {action}'})
                return
            if target_status == 'ACTIVE_DEV':
                max_dev = int(board.get('max_active_dev', 1))
                active_others = [p['project_id'] for p in board.get('projects', [])
                                 if p.get('status') == 'ACTIVE_DEV' and p.get('project_id') != pid]
                if len(active_others) >= max_dev:
                    self.send_json(409, {'error': f'已达并发上限 max_active_dev={max_dev}（当前活跃: {", ".join(active_others)}），请先暂停'})
                    return
            rec = write_receipt(root, {
                'kind': 'PROJECT_DECISION',
                'project_id': pid,
                'project_name': proj.get('name', pid),
                'action': action,
                'from_status': proj.get('status', ''),
                'to_status': target_status,
                'note': note or f'Owner 通过云端审批工作台执行 {action}',
            })
            self.send_json(200, {'ok': True, 'receipt': rec})
            return

        if path == '/api/receipts/global-stop':
            val = body.get('value')
            note = str(body.get('note') or '').strip()[:200]
            if not isinstance(val, bool):
                self.send_json(400, {'error': 'value 必须是布尔值'})
                return
            rec = write_receipt(root, {
                'kind': 'GLOBAL_STOP',
                'value': val,
                'note': note or ('Owner 触发全局急停' if val else 'Owner 解除全局急停'),
            })
            self.send_json(200, {'ok': True, 'receipt': rec})
            return

        if path == '/api/receipts/idea-decision':
            idea_id = str(body.get('idea_id') or '').strip()
            action = str(body.get('action') or '').strip().upper()
            note = str(body.get('note') or '').strip()[:300]
            if action not in ('PROMOTE_IDEA', 'SNOOZE_IDEA', 'ARCHIVE_IDEA'):
                self.send_json(400, {'error': f'不支持的点子动作: {action}'})
                return
            backlog = read_json_safe(os.path.join(root, '_dispatch', 'idea_backlog.json'), {})
            idea = next((x for x in (backlog.get('items') or []) if isinstance(x, dict) and x.get('idea_id') == idea_id), None)
            if not idea:
                self.send_json(404, {'error': f'未找到沉睡点子: {idea_id}'})
                return
            rec = write_receipt(root, {
                'kind': 'IDEA_DECISION',
                'idea_id': idea_id,
                'idea_title': str(idea.get('title') or idea_id),
                'source_kb_id': str(idea.get('source_kb_id') or ''),
                'action': action,
                'note': note or f'良通过云端工作台对点子执行 {action}',
            })
            auto_res = None
            if action == 'PROMOTE_IDEA' and body.get('auto_research', True):
                auto_res = enqueue_auto_research(
                    root,
                    dedupe_key=idea_id,
                    title=str(idea.get('title') or idea_id),
                    recommended_form=str(idea.get('recommended_form') or ''),
                    problem_desc=str(idea.get('pitch') or ''),
                    idea_id=idea_id,
                    source='PROMOTE_IDEA',
                )
            self.send_json(200, {'ok': True, 'receipt': rec, 'auto_research': auto_res})
            return

        if path == '/api/receipts/synergy-promote':
            group_id = str(body.get('group_id') or '').strip()[:40]
            mode = str(body.get('mode') or 'SELF_ITERATION').strip().upper()
            note = str(body.get('note') or '').strip()[:300]
            if mode not in ('SELF_ITERATION', 'NEW_PROJECT'):
                self.send_json(400, {'error': 'mode 必须为 SELF_ITERATION 或 NEW_PROJECT'})
                return
            backlog = read_json_safe(os.path.join(root, '_dispatch', 'idea_backlog.json'), {})
            groups = backlog.get('synergy_groups') if isinstance(backlog, dict) else []
            grp = next((g for g in (groups or []) if isinstance(g, dict) and g.get('group_id') == group_id), None)
            if not grp:
                self.send_json(404, {'error': f'未找到合并/联用组合: {group_id}'})
                return
            rec = write_receipt(root, {
                'kind': 'SYNERGY_DECISION',
                'group_id': group_id,
                'group_title': str(grp.get('group_title') or group_id),
                'relation_type': str(grp.get('relation_type') or ''),
                'combined_form': str(grp.get('combined_form') or ''),
                'member_ids': [str(m) for m in (grp.get('member_ids') or [])],
                'mode': mode,
                'note': note or ('良批准组合按自用迭代直接立项（免走外部需求验证画布）' if mode == 'SELF_ITERATION' else '良批准组合立项进入调研'),
            })
            auto_res = None
            if mode == 'NEW_PROJECT' and body.get('auto_research', True):
                auto_res = enqueue_auto_research(
                    root,
                    dedupe_key=group_id,
                    title=str(grp.get('group_title') or group_id),
                    recommended_form=str(grp.get('combined_form') or ''),
                    problem_desc=str(grp.get('why_combine') or ''),
                    idea_id=group_id,
                    source='SYNERGY_NEW_PROJECT',
                )
            self.send_json(200, {'ok': True, 'receipt': rec, 'auto_research': auto_res})
            return

        if path == '/api/canvas/dispatch-research':
            title = str(body.get('title') or '').strip()[:100]
            recommended_form = str(body.get('recommended_form') or '').strip()[:120]
            target_person = str(body.get('target_person') or '').strip()[:300]
            problem_desc = str(body.get('problem_desc') or '').strip()[:400]
            idea_id = str(body.get('idea_id') or '').strip()[:80]
            model_id = str(body.get('model') or 'deepseek-v4.1-flash').strip()
            if model_id not in SECRETARY_MODEL_IDS:
                model_id = 'deepseek-v4.1-flash'
            if not title:
                self.send_json(400, {'error': '请先填写「验证主题 / 点子名称」再派云端秘书调研'})
                return
            with _RESEARCH_LOCK:
                st = _load_research_store()
                st, _ch = _reconcile_research_state(root, st)
                if _ch:
                    _save_research_store(st)
                if st.get('state') == 'running' and (time.time() - float(st.get('started_ts') or 0)) < (CANVAS_RESEARCH_TIMEOUT_SEC + 20):
                    self.send_json(409, {'error': f'云端秘书正在调研「{st.get("title")}」，请稍候完成后再派下一个'})
                    return
                if int(st.get('today_count') or 0) >= CANVAS_RESEARCH_DAILY_CAP:
                    self.send_json(429, {'error': f'今日画布自动调研已达上限（{CANVAS_RESEARCH_DAILY_CAP} 次/天），防刷爆额度已熔断'})
                    return
                job_id = 'RES-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
                exp_rep = _make_research_report_name(title, now_iso())
                st.update({
                    'state': 'running',
                    'job_id': job_id,
                    'title': title,
                    'model': model_id or 'deepseek-v4.1-flash',
                    'started_at': now_iso(),
                    'started_ts': time.time(),
                    'elapsed_sec': 0,
                    'expected_report': exp_rep,
                    'report_name': '',
                    'draft': None,
                    'summary': '',
                    'error': '',
                    'today_count': int(st.get('today_count') or 0) + 1,
                })
                _save_research_store(st)
            t = threading.Thread(
                target=_run_canvas_research_bg,
                args=(root, job_id, title, recommended_form, target_person, problem_desc, idea_id, model_id),
                daemon=True,
            )
            t.start()
            self.send_json(200, {'ok': True, 'job_id': job_id, 'today_count': st['today_count'], 'daily_cap': CANVAS_RESEARCH_DAILY_CAP})
            return

        if path == '/api/canvas/research-ack':
            ack_id = str(body.get('job_id') or '').strip()[:80]
            with _RESEARCH_LOCK:
                st = _load_research_store()
                st['acked_job_id'] = ack_id or str(st.get('job_id') or '')
                _save_research_store(st)
            self.send_json(200, {'ok': True, 'acked_job_id': st['acked_job_id']})
            return

        if path == '/api/governance/assess':
            try:
                res = assess_governance_task(
                    files_count=int(body.get('files_count', 3)),
                    coupling=str(body.get('coupling') or 'medium'),
                    est_rounds=int(body.get('est_rounds', 1)),
                    task_type=str(body.get('task_type') or 'feature'),
                    batch_items=int(body.get('batch_items', 0)),
                    risk_level=str(body.get('risk_level') or 'low'),
                    task_title=str(body.get('task_title') or ''),
                    project_name=str(body.get('project_name') or ''),
                )
                self.send_json(200, {'ok': True, 'assessment': res})
            except (ValueError, TypeError) as e:
                self.send_json(400, {'error': f'评估参数错误：{e}'})
            return

        if path == '/api/receipts/demand-canvas':
            title = str(body.get('title') or '').strip()[:120]
            idea_id = str(body.get('idea_id') or '').strip()[:64]
            target_person = str(body.get('target_person') or '').strip()[:400]
            problem_desc = str(body.get('problem_desc') or '').strip()[:600]
            evidence_text = str(body.get('evidence_text') or '').strip()[:1500]
            red_team_notes = str(body.get('red_team_notes') or '').strip()[:800]
            zero_code_exp = str(body.get('zero_code_experiment') or '').strip()[:600]
            kill_criteria = str(body.get('kill_criteria') or '').strip()[:400]
            recommended_form = str(body.get('recommended_form') or '').strip()[:120]
            verdict = str(body.get('verdict') or '').strip().upper()
            if verdict not in ('GO', 'HOLD', 'KILL'):
                self.send_json(400, {'error': 'verdict 必须为 GO / HOLD / KILL'})
                return
            if not title or not target_person or not problem_desc:
                self.send_json(400, {'error': '请至少填写：验证主题、目标人群与聚集地、高频问题'})
                return
            if verdict == 'GO':
                if len(evidence_text) < 20:
                    self.send_json(400, {'error': '形态 C 硬门禁拦截：未填写足够的一手外部证据（至少 20 字真实差评/访谈/数据），禁止签发 GO'})
                    return
                if len(zero_code_exp) < 10 or len(kill_criteria) < 8:
                    self.send_json(400, {'error': '形态 C 硬门禁拦截：签发 GO 前必须明确 7 天 0 代码验证实验与 KILL 止损线'})
                    return
            rec = write_receipt(root, {
                'kind': 'DEMAND_CANVAS',
                'idea_id': idea_id,
                'title': title,
                'target_person': target_person,
                'problem_desc': problem_desc,
                'evidence_text': evidence_text,
                'red_team_notes': red_team_notes,
                'zero_code_experiment': zero_code_exp,
                'kill_criteria': kill_criteria,
                'recommended_form': recommended_form,
                'verdict': verdict,
                'note': f'人—问题—产品 4 步验真画布签发 {verdict}',
            })
            self.send_json(200, {'ok': True, 'receipt': rec})
            return

        if path == '/api/secretary/send':
            global _CHAT_BUSY
            text = str(body.get('text') or '').strip()
            model_id = str(body.get('model') or '').strip()
            if model_id not in SECRETARY_MODEL_IDS:
                self.send_json(400, {'error': f'不支持的云端秘书模型: {model_id}'})
                return
            if not text:
                self.send_json(400, {'error': '消息内容不能为空'})
                return
            if len(text) > 4000:
                self.send_json(400, {'error': '单条消息上限 4000 字'})
                return
            with _CHAT_LOCK:
                if _CHAT_BUSY:
                    self.send_json(409, {'error': '云端秘书正在处理上一条消息，请稍候片刻再发'})
                    return
                store = _load_chat_store()
                sid = str(store.get('session_id') or '')
                store['selected_model'] = model_id
                msg = {
                    'id': 'msg-' + secrets.token_hex(4),
                    'role': 'user',
                    'text': text,
                    'model': model_id or '容器默认',
                    'ts': now_iso(),
                    'status': 'ok',
                }
                store['messages'].append(msg)
                _save_chat_store(store)
                _CHAT_BUSY = True
            threading.Thread(target=_run_secretary_turn_bg, args=(text, sid, model_id), daemon=True).start()
            self.send_json(200, {'ok': True, 'busy': True, 'message': msg})
            return

        if path == '/api/secretary/reset':
            with _CHAT_LOCK:
                if _CHAT_BUSY:
                    self.send_json(409, {'error': '秘书正在回复中，稍后再重置会话'})
                    return
                _save_chat_store({'session_id': '', 'messages': []})
            self.send_json(200, {'ok': True})
            return

        self.send_json(404, {'error': 'unknown api endpoint'})


def create_server(host=HOST, port=PORT, data_root=DATA_ROOT):
    abs_root = os.path.abspath(data_root)
    if 'isolated-peer' in abs_root.replace('\\', '/').lower():
        raise RuntimeError('安全红线触发：严禁指向或访问 isolated-peer 目录！')
    srv = ThreadingHTTPServer((host, port), WorkbenchHandler)
    srv.data_root = abs_root
    return srv


if __name__ == '__main__':
    if len(AUTH_TOKEN) < 16:
        print('[ERR] 请通过环境变量 WB_WORKBENCH_TOKEN 设置至少 16 位的高熵访问口令', file=sys.stderr)
        sys.exit(2)
    server = create_server()
    print(f'[OK] wb-workbench v{VERSION} listening on http://{HOST}:{PORT} (data_root={server.data_root})')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n[OK] shutting down')
        server.server_close()
