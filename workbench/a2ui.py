"""Bounded, read-only parsing for the workbench's A2UI surface profile."""
import hashlib
import math
import re

import json
from pathlib import PurePosixPath


ALLOWED_COMPONENTS = {'Card', 'Table', 'Metric', 'Diff', 'Alert', 'Badge', 'Form', 'ActionBar'}
ALLOWED_TONES = {'neutral', 'brand', 'info', 'success', 'warning', 'destructive'}
ALLOWED_ACTIONS = {
    'OPEN_CANVAS', 'PROJECT_DECISION', 'IDEA_DECISION', 'SYNERGY_PROMOTE',
    'DISPATCH_RESEARCH', 'DISMISS_SURFACE',
}
ACTION_FIELDS = {
    'OPEN_CANVAS': ('report_name',),
    'PROJECT_DECISION': ('project_id', 'action'),
    'IDEA_DECISION': ('idea_id', 'action'),
    'SYNERGY_PROMOTE': ('group_id', 'mode'),
    'DISPATCH_RESEARCH': ('title', 'recommended_form', 'target_person', 'problem_desc', 'idea_id'),
    'DISMISS_SURFACE': (),
}
FIELD_TYPES = {'text', 'number', 'select', 'checkbox'}
VARIANTS = {'default', 'primary', 'outline', 'secondary', 'ghost', 'destructive'}
KEY = re.compile(r'[\w.-]{1,80}')
FENCE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')


def _list(value, limit):
    return value[:limit] if isinstance(value, list) else []


def _scalar(value):
    if type(value) is float and not math.isfinite(value):
        return ''
    if type(value) is int and abs(value) > 2**53 - 1:
        return ''
    return value if type(value) in (str, int, float, bool) else ''


def _text(value, limit=1000):
    value = _scalar(value)
    if not isinstance(value, str):
        value = str(value)
    # Discard lone surrogates accepted by JSON parsers but invalid in UTF-8 responses.
    return value[:limit].encode('utf-8', 'replace').decode('utf-8')


def _enum(value, choices, default):
    return value if isinstance(value, str) and value in choices else default


def _tone(value):
    return _enum(value, ALLOWED_TONES, 'neutral')


def _fields(raw):
    fields = []
    seen = set()
    for field in _list(raw, 16):
        if not isinstance(field, dict):
            continue
        name = _text(field.get('name') or field.get('id'), 80)
        kind = _enum(field.get('type'), FIELD_TYPES, '')
        if not KEY.fullmatch(name) or name in seen or not kind:
            continue
        seen.add(name)
        clean = {'name': name, 'type': kind, 'label': _text(field.get('label')) or name}
        if field.get('required') is True:
            clean['required'] = True
        value = field.get('value', field.get('default', ''))
        clean['value'] = value is True if kind == 'checkbox' else _text(value, 400)
        if kind == 'select':
            clean['options'] = []
            for option in _list(field.get('options'), 24):
                if isinstance(option, dict):
                    v = _text(option.get('value'), 120)
                    clean['options'].append({'value': v, 'label': _text(option.get('label'), 120) or v})
                elif isinstance(option, str):
                    clean['options'].append(_text(option, 120))
        fields.append(clean)
    return fields


def _actions(raw):
    clean = []
    for action in _list(raw, 8):
        if not isinstance(action, dict):
            continue
        receipt = _enum(action.get('receiptType'), ALLOWED_ACTIONS, '')
        if not receipt:
            continue
        payload = action.get('payload')
        payload = payload if isinstance(payload, dict) else {}
        clean.append({
            'id': _text(action.get('id'), 80),
            'label': _text(action.get('label'), 80),
            'variant': _enum(action.get('variant'), VARIANTS, 'outline'),
            'receiptType': receipt,
            'payload': {key: _text(payload[key], 400) for key in ACTION_FIELDS[receipt] if key in payload},
        })
    return clean


def sanitize_a2ui_surface(raw: dict, max_depth: int = 4) -> dict:
    """Keep declarative data only, with bounded nesting and a total component budget."""
    raw = raw if isinstance(raw, dict) else {}
    if isinstance(raw.get('createSurface'), dict):
        raw = {**raw, **raw['createSurface']}
    budget = 64

    def components(items, depth):
        nonlocal budget
        clean = []
        if depth > max_depth:
            return clean
        for item in _list(items, 24):
            if budget <= 0:
                break
            budget -= 1
            item = item if isinstance(item, dict) else {}
            kind = item.get('type')
            if not isinstance(kind, str) or kind not in ALLOWED_COMPONENTS:
                summary = re.sub(r'<[^>]*>', '', _text(kind, 100))
                clean.append({'type': 'Alert', 'tone': 'info', 'title': '已拦截非白名单组件',
                              'body': '组件类型：' + (summary or '未识别')})
                continue
            result = {'type': kind}
            text_fields = {
                'Card': ('title', 'subtitle'), 'Metric': ('label', 'value', 'delta'),
                'Diff': ('filename', 'before', 'after'), 'Alert': ('title', 'body'),
                'Badge': ('text',), 'Form': ('form_id', 'submit_label'),
            }
            for key in text_fields.get(kind, ()):
                if key in item:
                    limit = 12000 if key in ('before', 'after') else 1000
                    result[key] = _text(item[key], limit)
            if kind in ('Metric', 'Alert', 'Badge'):
                result['tone'] = _tone(item.get('tone'))
            if kind == 'Card':
                badge = item.get('badge')
                if isinstance(badge, dict):
                    result['badge'] = {'text': _text(badge.get('text')), 'tone': _tone(badge.get('tone'))}
                elif isinstance(badge, str):
                    result['badge'] = _text(badge)
                result['children'] = components(item.get('children'), depth + 1)
            elif kind == 'Table':
                cols = [_text(col, 120) for col in _list(item.get('columns'), 12)]
                result['columns'] = cols
                result['rows'] = [[_text(cell, 400) for cell in row[:len(cols)]]
                                  for row in _list(item.get('rows'), 40) if isinstance(row, list)]
                highlight = item.get('highlightRow')
                if type(highlight) is int and 0 <= highlight < len(result['rows']):
                    result['highlightRow'] = highlight
            elif kind == 'Form':
                result['fields'] = _fields(item.get('fields'))
            elif kind == 'ActionBar':
                result['actions'] = _actions(item.get('actions'))
            clean.append(result)
        return clean

    return {
        'surface_id': _text(raw.get('surface_id') or raw.get('surfaceId'), 120),
        'title': _text(raw.get('title'), 200),
        'subtitle': _text(raw.get('subtitle'), 400),
        'components': components(raw.get('components'), 1),
    }


def extract_a2ui_from_text(text: str) -> tuple[str, list[dict]]:
    """Extract A2UI fences at the Markdown block level, preserving invalid blocks."""
    lines = text.splitlines(keepends=True)
    clean, surfaces = [], []
    start, marker, is_a2ui = 0, '', False
    for i, line in enumerate(lines):
        fence = FENCE.fullmatch(line.rstrip('\r\n'))
        if not fence:
            if not marker:
                clean.append(line)
            continue
        token, info = fence.groups()
        if not marker:
            start, marker = i, token
            is_a2ui = token.startswith('`') and info.strip() == 'a2ui'
        elif token.startswith(marker) and not info.strip():
            surface = None
            if is_a2ui and len(surfaces) < 8:
                block = ''.join(lines[start + 1:i])
                if len(block) <= 65536:
                    try:
                        raw = json.loads(block)
                        if isinstance(raw, dict):
                            surface = sanitize_a2ui_surface(raw)
                    except (ValueError, RecursionError):
                        pass
            if surface is None:
                clean.extend(lines[start:i + 1])
            else:
                surfaces.append(surface)
            marker = ''
    if marker:
        clean.extend(lines[start:])
    return ''.join(clean), surfaces


def _report_lines(text):
    lines = []
    marker = ''
    for line in text.splitlines():
        fence = FENCE.fullmatch(line)
        if not marker:
            if fence:
                marker = fence[1]
            else:
                lines.append(line)
        elif fence and fence[1].startswith(marker) and not fence[2].strip():
            marker = ''
    return lines


def _strip_md_inline(value: str) -> str:
    text = str(value or '')
    text = re.sub(r'<br\s*/?>', ' ', text, flags=re.I)
    text = re.sub(r'!\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'`([^`]*)`', r'\1', text)
    text = re.sub(r'\*\*([^*]+)\*\*', r'\1', text)
    text = re.sub(r'__([^_]+)__', r'\1', text)
    text = re.sub(r'(?<!\*)\*([^*\n]+)\*(?!\*)', r'\1', text)
    text = re.sub(r'~~([^~]+)~~', r'\1', text)
    text = text.replace('**', '').replace('`', '')
    return re.sub(r'\s+', ' ', text).strip()


def _report_tables(lines):
    def cells(line):
        line = line.strip().removeprefix('|')
        if line.endswith('|') and not line.endswith(r'\|'):
            line = line[:-1]
        return [_strip_md_inline(c.strip().replace(r'\|', '|')) for c in re.split(r'(?<!\\)\|', line)]

    count, first = 0, None
    i = 0
    while i + 1 < len(lines):
        cols = cells(lines[i])
        sep = cells(lines[i + 1])
        if len(cols) < 2 or len(cols) != len(sep) or not all(re.fullmatch(r':?-{3,}:?', c) for c in sep):
            i += 1
            continue
        count += 1
        i += 2
        rows = []
        while i < len(lines) and len(row := cells(lines[i])) == len(cols):
            if len(rows) < 8:
                rows.append(row)
            i += 1
        if first is None:
            first = {'type': 'Table', 'columns': cols, 'rows': rows}
    return count, first


def extract_report_verdict(report_text: str) -> str:
    """确定性提取报告的显式拍板结论（GO / HOLD / KILL），绝不被条件句或标题枚举覆盖。"""
    lines = _report_lines(report_text)
    explicit_pat = re.compile(
        r'(?:最终建议|最终拍板|拍板建议|拍板结论|拍板|建议结论|推荐结论|最终结论|最终判定|VERDICT)\s*[:：]\s*[「『"\'【]?\s*(GO|HOLD|KILL)\b',
        re.I | re.ASCII,
    )
    enum_pat = re.compile(r'GO\s*[/／|]\s*HOLD|HOLD\s*[/／|]\s*KILL', re.I | re.ASCII)
    neg_cond_pat = re.compile(
        r'(?:不等于|不是|并非|非|未达到|尚不能|不直接|重新评估为|转为|升级为|降级为)[^。\n]{0,12}\b(?:GO|HOLD|KILL)\b',
        re.I | re.ASCII,
    )
    # 1) 优先全篇匹配显式「最终建议：HOLD」等权威声明（首次命中即锁定，不被后文条件句覆盖）
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('#'):
            continue
        point = _strip_md_inline(re.sub(r'^(?:[-*+]\s+|\d+[.)、]\s*|>\s*)', '', stripped))
        if not point or enum_pat.search(point):
            continue
        m = explicit_pat.search(point)
        if m:
            return m.group(1).upper()

    # 2) 次选：在 H2+ 拍板/结论章节内寻找首条非枚举、非否定条件句的明确结论
    in_verdict_sec = False
    for line in lines:
        stripped = line.strip()
        plain = _strip_md_inline(stripped)
        if stripped.startswith('#'):
            level = len(stripped) - len(stripped.lstrip('#'))
            in_verdict_sec = level >= 2 and bool(re.search(r'最终|拍板|建议|结论|verdict', plain, re.I))
            continue
        if not in_verdict_sec or stripped.startswith('|'):
            continue
        point = _strip_md_inline(re.sub(r'^(?:[-*+]\s+|\d+[.)、]\s*|>\s*)', '', stripped))
        if not point or enum_pat.search(point) or neg_cond_pat.search(point):
            continue
        m = re.search(r'\b(GO|HOLD|KILL)\b', point, re.I | re.ASCII)
        if m:
            return m.group(1).upper()
    return ''


def build_report_a2ui_surface(report_name: str, report_text: str,
                              canvas_draft: dict | None = None) -> dict:
    lines = _report_lines(report_text)
    raw_title = next((line[2:].strip() for line in lines if line.startswith('# ')),
                     PurePosixPath(report_name).stem)
    title = _strip_md_inline(raw_title)
    verdict = extract_report_verdict(report_text)
    native = ''
    risks = []
    risk_section = False
    native_section = False
    meta_prefix = re.compile(r'^(?:审计日期|审计基准|隐私合规|同步时间|生效日期|复盘日期|版本|对应工单|来源审查|交付日期)[:：]')
    for line in lines:
        stripped = line.strip()
        is_quote = stripped.startswith('>')
        plain = _strip_md_inline(stripped)
        if stripped.startswith('#'):
            level = len(stripped) - len(stripped.lstrip('#'))
            risk_section = level >= 2 and bool(re.search(r'风险|红线|缺口|局限', plain))
            native_section = level >= 2 and bool(re.search(r'AI[ -]Native', plain, re.I))
        point = _strip_md_inline(re.sub(r'^(?:[-*+]\s+|\d+[.)、]\s*|#{1,6}\s+|>\s*)', '', stripped))
        native_label = re.search(r'AI[ -]Native\s*(?:定位|定级|评估|结论|形态)?\s*[:：]\s*(.+)', point, re.I)
        if not native and native_label and not meta_prefix.match(point):
            native = native_label[1]
        elif not native and native_section and point and not is_quote and not stripped.startswith(('#', '|')) and not meta_prefix.match(point):
            native = point
        if (len(risks) < 3 and point and not is_quote and not stripped.startswith(('#', '|'))
                and not meta_prefix.match(point)
                and (risk_section or re.search(r'风险|红线|缺口', point))):
            risks.append(point)
    if not verdict and isinstance(canvas_draft, dict):
        verdict = _enum(canvas_draft.get('suggested_verdict'), {'GO', 'HOLD', 'KILL'}, '')
    table_count, table = _report_tables(lines)
    tone = {'GO': 'success', 'HOLD': 'warning', 'KILL': 'destructive'}.get(verdict, 'info')
    metrics = [('推荐结论', verdict or '未提取', tone),
               ('报告字数', len(re.sub(r'\s', '', report_text)), 'neutral'),
               ('识别表格数', table_count, 'neutral'),
               ('AI Native 定位', native[:180] or '报告未明确说明', 'neutral')]
    children = [{'type': 'Metric', 'label': label, 'value': value, 'tone': t}
                for label, value, t in metrics]
    if table:
        children.append(table)
    children.extend({'type': 'Alert', 'title': '风险警示', 'body': risk, 'tone': 'warning'}
                    for risk in risks)
    children.append({'type': 'ActionBar', 'actions': [
        {'id': 'open-canvas', 'label': '一键带入 4 步需求画布', 'variant': 'primary',
         'receiptType': 'OPEN_CANVAS', 'payload': {'report_name': report_name}},
        {'id': 'dismiss', 'label': '收起动态卡片', 'variant': 'outline',
         'receiptType': 'DISMISS_SURFACE'},
    ]})
    return sanitize_a2ui_surface({
        'surface_id': 'report-' + hashlib.sha256(report_name.encode('utf-8')).hexdigest()[:16],
        'components': [{'type': 'Card', 'title': title,
                        'badge': {'text': verdict or '调研报告', 'tone': tone}, 'children': children}],
    })
