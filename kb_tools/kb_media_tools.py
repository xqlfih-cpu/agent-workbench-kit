#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
_dispatch/kb_media_tools.py — 知识库多媒体分层工具 v2.0（稳态高信息量关键帧 + 本地冷库切片）

架构分层：
  1. 热库关键帧（随 00_正式库 同步云端，单张 15-60 KB WebP）：
     <WORKSPACE_ROOT>\KnowledgeBase\00_正式库\assets\<KB-ID>\frame_00m08s.webp
  2. 冷库视频切片（仅存本机，绝不推云端，防原视频下架）：
     <WORKSPACE_ROOT>\KnowledgeBase\_media_local\<KB-ID>\clip_00m00s_01m04s.mp4

v2.0 核心升级（2026-12-26）：
  - 废除容易卡在转场炫光/动画起步瞬间的裸 `scene > 0.22` 硬截法；
  - 改为「单遍低清全片扫描 → 避开片头/片尾与转场瞬变 → 裁剪顶部水印与底部字幕区后计算真实内容信息密度
    (边缘/文字密度 + 非背景覆盖率) → 视觉指纹去重与明暗多样性加权 → 局部稳态峰微调」；
  - 彻底淘汰白板清屏废帧、炫光转场废帧与连续重复 IDE 画面，精准抓取架构图、对比表与完整 PPT 页；
  - 支持按视频时长自适应抽帧数（`--max-frames 0`：短片 5 张 / 中片 7 张 / 长片 9 张），全离线 0 API 费。

用法：
  python _dispatch/kb_media_tools.py keyframes --bvid BV1tqy5zJEjp --kb-id KB-02-061 --max-frames 0 --clean
  python _dispatch/kb_media_tools.py clip --bvid BV1EuUUz3ELc --kb-id KB-02-060 --start 00:00 --end 01:04
"""
from __future__ import annotations

import os
import re
import sys
import json
import math
import shutil
import argparse
import datetime
import subprocess
from pathlib import Path

if sys.stdout is not None:
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

VERSION = '2.0.0'
DISPATCH_ROOT = Path(__file__).resolve().parent
WORKSPACE_ROOT = DISPATCH_ROOT.parent
KB_ROOT = WORKSPACE_ROOT / 'KnowledgeBase'
HOT_ASSETS_ROOT = KB_ROOT / '00_正式库' / 'assets'
COLD_MEDIA_ROOT = KB_ROOT / '_media_local'
RAW_CACHE_DIR = COLD_MEDIA_ROOT / '_cache'

UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

# Low-res scan dimensions for pure-Python visual analysis (fast & zero external deps)
SCAN_W = 128
SCAN_H = 72


def _hidden_kw(timeout: int = 120, text: bool = False) -> dict:
    kw: dict = {'capture_output': True, 'timeout': timeout}
    if text:
        kw.update(text=True, encoding='utf-8', errors='replace')
    if os.name == 'nt':
        kw['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        si = subprocess.STARTUPINFO()
        si.dwFlags |= getattr(subprocess, 'STARTF_USESHOWWINDOW', 1)
        si.wShowWindow = 0
        kw['startupinfo'] = si
    return kw


def find_ffmpeg() -> str:
    found = shutil.which('ffmpeg')
    if found:
        return found
    for cand in (
        Path.home() / 'AppData' / 'Local' / 'Programs' / 'ffmpeg-9.1-essentials_build' / 'bin' / 'ffmpeg.exe',
    ):
        if cand.is_file():
            return str(cand)
    raise RuntimeError('未找到 ffmpeg，请先安装或加入 PATH')


def curl_json(url: str, timeout: int = 25) -> dict:
    cmd = [
        'curl.exe', '--noproxy', '*', '-sSL', '--compressed', '--max-time', str(timeout),
        '-A', UA, '-H', 'Referer: https://www.bilibili.com/', url,
    ]
    r = subprocess.run(cmd, **_hidden_kw(timeout=timeout + 5, text=False))
    if r.returncode != 0:
        raise RuntimeError(f'curl failed rc={r.returncode}: {url}')
    return json.loads(r.stdout.decode('utf-8', errors='replace'))


def resolve_bili_meta(bvid: str, cid: int | None = None) -> tuple[int, int, str, str]:
    """Return (cid, duration_sec, title, desc) for a Bilibili bvid."""
    j = curl_json(f'https://api.bilibili.com/x/web-interface/view?bvid={bvid}')
    if j.get('code') != 0:
        raise RuntimeError(f'bilibili view API error: {j.get("code")} {j.get("message")}')
    data = j.get('data') or {}
    real_cid = int(cid or data.get('cid') or ((data.get('pages') or [{}])[0].get('cid') or 0))
    duration = int(data.get('duration') or 0)
    title = str(data.get('title') or bvid)
    desc = str(data.get('desc') or '')
    if not real_cid:
        raise RuntimeError(f'无法解析 cid: {bvid}')
    return real_cid, duration, title, desc


def _download_urls(urls: list[str], out_path: Path, timeout: int = 180) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.is_file() and out_path.stat().st_size > 8192:
        return out_path
    last_err = ''
    for u in urls:
        if not u:
            continue
        cmd = [
            'curl.exe', '--noproxy', '*', '-sSL', '--max-time', str(timeout),
            '-A', UA, '-H', 'Referer: https://www.bilibili.com/',
            '-o', str(out_path), u,
        ]
        r = subprocess.run(cmd, **_hidden_kw(timeout=timeout + 10, text=False))
        if r.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 8192:
            return out_path
        last_err = f'rc={r.returncode} size={out_path.stat().st_size if out_path.is_file() else 0}'
    raise RuntimeError(f'下载 B 站流失败: {last_err}')


def fetch_bili_dash_streams(bvid: str, cid: int, *, need_audio: bool = False) -> tuple[Path, Path | None]:
    """Download Bilibili public DASH video (preferring <=1080p AVC) and optional audio."""
    RAW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    vid_path = RAW_CACHE_DIR / f'{bvid}_{cid}_video.m4s'
    aud_path = (RAW_CACHE_DIR / f'{bvid}_{cid}_audio.m4s') if need_audio else None

    need_vid_dl = not (vid_path.is_file() and vid_path.stat().st_size > 8192)
    need_aud_dl = bool(aud_path and not (aud_path.is_file() and aud_path.stat().st_size > 4096))
    if not need_vid_dl and not need_aud_dl:
        return vid_path, aud_path

    j = curl_json(f'https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&fnval=16')
    if j.get('code') != 0:
        raise RuntimeError(f'playurl error code={j.get("code")} msg={j.get("message")}')
    dash = (j.get('data') or {}).get('dash') or {}

    if need_vid_dl:
        videos = dash.get('video') or []
        if not videos:
            raise RuntimeError('未找到 B 站 DASH 视频流')
        avc = [v for v in videos if int(v.get('codecid') or 0) == 7]
        pool = avc or videos
        le_1080 = [v for v in pool if int(v.get('height') or 0) <= 1080]
        chosen = sorted(le_1080 or pool, key=lambda x: (int(x.get('height') or 0), int(x.get('bandwidth') or 0)))[-1]
        v_urls = [chosen.get('baseUrl') or chosen.get('base_url')] + list(chosen.get('backupUrl') or chosen.get('backup_url') or [])
        _download_urls(v_urls, vid_path, timeout=180)

    if need_aud_dl and aud_path is not None:
        audios = dash.get('audio') or []
        if audios:
            chosen_a = sorted(audios, key=lambda x: int(x.get('bandwidth') or 0))[-1]
            a_urls = [chosen_a.get('baseUrl') or chosen_a.get('base_url')] + list(chosen_a.get('backupUrl') or chosen_a.get('backup_url') or [])
            _download_urls(a_urls, aud_path, timeout=120)
        else:
            aud_path = None

    return vid_path, aud_path


def parse_timestamp_sec(ts: str) -> float:
    s = ts.strip()
    if re.fullmatch(r'\d+(?:\.\d+)?', s):
        return float(s)
    parts = [float(x) for x in s.split(':')]
    if len(parts) == 2:
        return parts[0] * 60.0 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
    raise ValueError(f'无法解析时间戳: {ts}')


def fmt_ts_tag(sec: float) -> str:
    total = max(0, int(round(sec)))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f'{h:02d}h{m:02d}m{s:02d}s' if h else f'{m:02d}m{s:02d}s'


def fmt_ts_clock(sec: float) -> str:
    total = max(0, int(round(sec)))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f'{h:02d}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


def probe_duration(ffmpeg_exe: str, video_path: Path) -> float:
    cmd = [ffmpeg_exe, '-hide_banner', '-i', str(video_path)]
    r = subprocess.run(cmd, **_hidden_kw(timeout=30, text=True))
    m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', r.stderr or '')
    if not m:
        return 60.0
    return int(m.group(1)) * 3600.0 + int(m.group(2)) * 60.0 + float(m.group(3))


def parse_desc_chapters(desc: str, duration: float) -> list[float]:
    """Extract author-written chapter timestamps from video description (e.g., 02:15 架构拆解)."""
    pts: list[float] = []
    for m in re.finditer(r'(?m)^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s+\S+', desc or ''):
        h = int(m.group(1) or 0)
        mm = int(m.group(2))
        ss = int(m.group(3))
        t = h * 3600.0 + mm * 60.0 + ss
        if 0.0 <= t < duration - 3.0:
            pts.append(t)
    return sorted(set(pts))


def adaptive_frame_budget(duration: float, requested: int) -> int:
    if requested and requested > 0:
        return requested
    if duration <= 180:
        return 5
    if duration <= 900:
        return 7
    return 9


def _analyze_gray_frame(buf: bytes, w: int = SCAN_W, h: int = SCAN_H) -> dict:
    """Compute visual quality metrics strictly on the inner content area (excluding top watermark & bottom subtitles)."""
    y0 = int(h * 0.09)
    y1 = int(h * 0.82)
    x0 = int(w * 0.04)
    x1 = int(w * 0.96)

    # 1) Dominant background bin (16-level histogram) & mean brightness
    hist = [0] * 16
    total_px = 0
    lum_sum = 0
    bright_wash = 0
    for y in range(y0, y1):
        row = y * w
        for x in range(x0, x1):
            v = buf[row + x]
            hist[v >> 4] += 1
            lum_sum += v
            if v >= 246:
                bright_wash += 1
            total_px += 1

    if total_px == 0:
        return {'score': 0.0, 'mean': 0.0, 'edge': 0.0, 'non_bg': 0.0, 'fp': [0] * 64, 'is_bright': False}

    dom_bin = max(range(16), key=lambda b: hist[b])
    dom_val = dom_bin * 16 + 8
    mean_lum = lum_sum / total_px

    # 2) Sharp edge density (text/diagram/table lines) & non-background content coverage
    edge_hits = 0
    non_bg = 0
    grad_sum = 0
    for y in range(y0, y1 - 1):
        row = y * w
        nxt = (y + 1) * w
        for x in range(x0, x1 - 1):
            v = buf[row + x]
            if abs(v - dom_val) >= 22:
                non_bg += 1
            gx = abs(v - buf[row + x + 1])
            gy = abs(v - buf[nxt + x])
            g = gx + gy
            grad_sum += g
            if g >= 34:
                edge_hits += 1

    inner_px = max(1, (y1 - y0 - 1) * (x1 - x0 - 1))
    edge_density = edge_hits / inner_px       # crisp text / box borders / charts
    non_bg_ratio = non_bg / total_px          # rejects blank white/black slides!
    wash_ratio = bright_wash / total_px       # detects flash/glare overexposure

    # 3) 8x8 coarse brightness fingerprint + 8x8 structural EDGE fingerprint (separates different slides on same background!)
    fp: list[int] = []
    edge_fp: list[int] = []
    cw = max(1, (x1 - x0) // 8)
    ch = max(1, (y1 - y0) // 8)
    for by in range(8):
        sy = y0 + by * ch
        for bx in range(8):
            sx = x0 + bx * cw
            s = 0
            eg = 0
            c = 0
            for yy in range(sy, min(y1 - 1, sy + ch)):
                rr = yy * w
                rn = (yy + 1) * w
                for xx in range(sx, min(x1 - 1, sx + cw)):
                    v = buf[rr + xx]
                    s += v
                    g = abs(v - buf[rr + xx + 1]) + abs(v - buf[rn + xx])
                    if g >= 30:
                        eg += 1
                    c += 1
            denom = max(1, c)
            fp.append(s // denom)
            edge_fp.append(min(255, int((eg / denom) * 420)))

    # Composite content richness score:
    # - Strongly penalize blank slides (non_bg_ratio < 0.08) or pure white flash (wash_ratio > 0.88)
    # - Reward sharp diagram/chart/table/code edges + healthy content coverage (12%~75%)
    coverage_factor = min(1.0, non_bg_ratio / 0.16)
    if non_bg_ratio < 0.055:
        coverage_factor *= 0.12
    # Boost clean light-background slides/architecture diagrams/tables over monotonous dark IDE walls
    diagram_boost = 1.48 if (mean_lum >= 140 and edge_density >= 0.055 and non_bg_ratio >= 0.09) else 1.0
    wash_penalty = 0.20 if (wash_ratio > 0.86 and edge_density < 0.04) else 1.0
    score = (edge_density * 2.4 + min(0.35, (grad_sum / inner_px) / 80.0)) * coverage_factor * diagram_boost * wash_penalty

    return {
        'score': round(score, 4),
        'mean': round(mean_lum, 1),
        'edge': round(edge_density, 4),
        'non_bg': round(non_bg_ratio, 4),
        'wash': round(wash_ratio, 4),
        'fp': fp,
        'edge_fp': edge_fp,
        'is_bright': mean_lum >= 135,
    }


def _fp_dist(a: list[int], b: list[int]) -> float:
    """Normalized L1 distance in [0, 1] between two 64-cell fingerprints."""
    if not a or not b or len(a) != len(b):
        return 1.0
    return sum(abs(x - y) for x, y in zip(a, b)) / (len(a) * 255.0)


def _visual_dist(info_a: dict, info_b: dict) -> float:
    """Combined brightness + structural edge distance so different slides on the same canvas stay distinct."""
    d_lum = _fp_dist(info_a.get('fp') or [], info_b.get('fp') or [])
    d_edg = _fp_dist(info_a.get('edge_fp') or [], info_b.get('edge_fp') or [])
    return max(d_lum, d_edg * 0.85)


def _probe_single_gray(ffmpeg_exe: str, video_path: Path, t: float) -> bytes | None:
    cmd = [
        ffmpeg_exe, '-hide_banner', '-loglevel', 'error',
        '-ss', f'{max(0.0, t):.2f}', '-i', str(video_path),
        '-frames:v', '1',
        '-vf', f'scale={SCAN_W}:{SCAN_H}',
        '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
    ]
    r = subprocess.run(cmd, **_hidden_kw(timeout=20, text=False))
    need = SCAN_W * SCAN_H
    if r.returncode == 0 and len(r.stdout) >= need:
        return r.stdout[:need]
    return None


def _scan_video_candidates(ffmpeg_exe: str, video_path: Path, duration: float) -> list[dict]:
    """Single-pass fast low-res timeline scan (~100-180 frames) to score every moment."""
    # Aim for ~140 samples across the whole video (step 2s..14s)
    step = max(2.0, min(14.0, duration / 140.0))
    if duration <= 90:
        step = max(1.5, duration / 40.0)
    cmd = [
        ffmpeg_exe, '-hide_banner', '-loglevel', 'error',
        '-i', str(video_path),
        '-vf', f'fps=1/{step:.3f},scale={SCAN_W}:{SCAN_H}',
        '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
    ]
    r = subprocess.run(cmd, **_hidden_kw(timeout=180, text=False))
    frame_bytes = SCAN_W * SCAN_H
    raw = r.stdout or b''
    n = len(raw) // frame_bytes
    if n == 0:
        return []

    samples: list[dict] = []
    for i in range(n):
        t = min(duration - 0.5, (i + 0.5) * step)
        chunk = raw[i * frame_bytes : (i + 1) * frame_bytes]
        info = _analyze_gray_frame(chunk)
        info['t'] = round(t, 2)
        samples.append(info)

    # Mark local visual transitions (between consecutive scan samples)
    for i, s in enumerate(samples):
        d_prev = _visual_dist(s, samples[i - 1]) if i > 0 else 0.0
        d_next = _visual_dist(s, samples[i + 1]) if i + 1 < n else 0.0
        s['d_prev'] = round(d_prev, 4)
        s['d_next'] = round(d_next, 4)
        # Frames right before a big slide change (d_next high, d_prev low) are often COMPLETE animated slides!
        if d_prev < 0.08 and d_next >= 0.14 and s['non_bg'] >= 0.08:
            s['score'] = round(s['score'] * 1.18, 4)
        # Frames changing on BOTH sides are mid-transition / flashy animations -> heavily penalize!
        if d_prev >= 0.18 and d_next >= 0.18:
            s['score'] = round(s['score'] * 0.35, 4)
    return samples


def _refine_to_settled_peak(ffmpeg_exe: str, video_path: Path, t: float, duration: float) -> tuple[float, dict]:
    """Check a tight local window around t and pick the most stable (zero lens-flare/motion) & crispest frame."""
    # Probe offsets: t, t+1.2, t+2.4 (or backward if near end)
    offsets = [0.0, 1.4, 2.8] if t + 3.5 < duration else [-2.4, -1.2, 0.0]
    best_t = t
    best_info: dict | None = None
    best_val = -1.0

    for off in offsets:
        cand_t = max(2.0, min(duration - 1.0, t + off))
        b0 = _probe_single_gray(ffmpeg_exe, video_path, cand_t)
        b1 = _probe_single_gray(ffmpeg_exe, video_path, min(duration - 0.5, cand_t + 0.8))
        if not b0:
            continue
        info = _analyze_gray_frame(b0)
        motion = 0.0
        if b1:
            info1 = _analyze_gray_frame(b1)
            motion = _fp_dist(info['fp'], info1['fp'])
        info['motion'] = round(motion, 4)
        # Reject flash transitions / heavy motion (motion >= 0.055)
        stability = 1.0 if motion < 0.025 else (0.65 if motion < 0.055 else 0.12)
        val = info['score'] * stability
        if val > best_val:
            best_val = val
            best_t = cand_t
            best_info = info

    return round(best_t, 2), (best_info or {'score': 0.0, 'motion': 0.0, 'fp': []})


def select_smart_timestamps(
    ffmpeg_exe: str,
    video_path: Path,
    duration: float,
    desc: str,
    explicit_pts: list[float],
    max_frames: int,
) -> tuple[list[dict], int]:
    """Select high-information, transition-free, visually diverse keyframes across the timeline."""
    duration = max(3.0, float(duration))
    samples = _scan_video_candidates(ffmpeg_exe, video_path, duration)
    if not samples:
        # Rare fallback if pipe decode failed
        pts = [round(duration * (0.08 + 0.84 * (i + 0.5) / max_frames), 2) for i in range(max_frames)]
        return [{'t': t, 'reason': 'uniform_fallback', 'score': 0.0} for t in pts], 0

    scene_cuts = sum(1 for s in samples if s['d_prev'] >= 0.14)
    # Skip opening greeting ("哈喽大家好") & closing outro unless video is ultra-short
    start_guard = 1.5 if duration <= 90 else max(8.0, min(25.0, duration * 0.03))
    end_guard = duration - (1.0 if duration <= 90 else max(6.0, min(20.0, duration * 0.025)))
    usable = [s for s in samples if start_guard <= s['t'] <= end_guard] or samples

    min_gap = max(3.0, duration / (max_frames * 2.2))
    chosen: list[dict] = []

    def is_diverse(cand_info: dict, cand_t: float, min_dist: float = 0.065) -> bool:
        for ch in chosen:
            if abs(cand_t - ch['t']) < min_gap:
                return False
            if _visual_dist(cand_info, ch) < min_dist:
                return False
        return True

    # 1) Explicit user-requested timestamps always win first
    for et in explicit_pts:
        t_ref, info = _refine_to_settled_peak(ffmpeg_exe, video_path, et, duration)
        chosen.append({'t': t_ref, 'fp': info.get('fp', []), 'edge_fp': info.get('edge_fp', []), 'score': info.get('score', 0.0), 'reason': 'explicit'})

    # 2) Build time windows (prefer author chapters if >= 3 exist, else equal segments)
    chapters = parse_desc_chapters(desc, duration)
    windows: list[tuple[float, float]] = []
    if len(chapters) >= 3:
        bounds = chapters + [end_guard]
        for a, b in zip(bounds[:-1], bounds[1:]):
            if b - a >= 8.0:
                windows.append((max(start_guard, a + 2.0), min(end_guard, b - 1.5)))
    if not windows:
        span = max(1.0, end_guard - start_guard)
        win_cnt = max(1, max_frames - len(chosen))
        for i in range(win_cnt):
            windows.append((start_guard + span * i / win_cnt, start_guard + span * (i + 1) / win_cnt))

    # 3) Pick best visually-rich, diverse frame from each time window
    win_candidates = []
    for w_idx, (wa, wb) in enumerate(windows):
        sub = [s for s in usable if wa <= s['t'] <= wb]
        if sub:
            sub.sort(key=lambda x: x['score'], reverse=True)
            win_candidates.append((sub[0]['score'], w_idx, sub))
    win_candidates.sort(key=lambda x: x[0], reverse=True)

    for _peak, _widx, sub in win_candidates:
        if len(chosen) >= max_frames:
            break
        picked = None
        for cand in sub[:8]:
            if cand['non_bg'] < 0.055:
                continue
            if not is_diverse(cand, cand['t'], min_dist=0.065):
                continue
            t_ref, info = _refine_to_settled_peak(ffmpeg_exe, video_path, cand['t'], duration)
            if info.get('motion', 0.0) >= 0.06:
                continue
            if info.get('non_bg', 0.0) < 0.055:
                continue
            if not is_diverse(info, t_ref, min_dist=0.055):
                continue
            picked = {'t': t_ref, 'fp': info.get('fp', cand['fp']), 'edge_fp': info.get('edge_fp', cand.get('edge_fp', [])), 'score': info.get('score', cand['score']), 'motion': info.get('motion', 0.0), 'reason': 'smart_window_peak'}
            break
        if picked:
            chosen.append(picked)

    # 4) Global top-up if any window was blank/duplicate -> pick remaining highest-value distinct slides
    if len(chosen) < max_frames:
        global_sorted = sorted(usable, key=lambda x: x['score'], reverse=True)
        for cand in global_sorted:
            if len(chosen) >= max_frames:
                break
            if cand['non_bg'] < 0.055:
                continue
            if not is_diverse(cand, cand['t'], min_dist=0.055):
                continue
            t_ref, info = _refine_to_settled_peak(ffmpeg_exe, video_path, cand['t'], duration)
            if info.get('motion', 0.0) >= 0.06 or info.get('non_bg', 0.0) < 0.055:
                continue
            if not is_diverse(info, t_ref, min_dist=0.048):
                continue
            chosen.append({'t': t_ref, 'fp': info.get('fp', cand['fp']), 'edge_fp': info.get('edge_fp', cand.get('edge_fp', [])), 'score': info.get('score', cand['score']), 'motion': info.get('motion', 0.0), 'reason': 'smart_global_peak'})

    chosen.sort(key=lambda x: x['t'])
    return chosen[:max_frames], scene_cuts


def extract_webp_keyframes(
    bvid: str,
    kb_id: str,
    *,
    cid: int | None = None,
    explicit_timestamps: list[float] | None = None,
    max_frames: int = 0,
    clean_old: bool = False,
) -> dict:
    ffmpeg_exe = find_ffmpeg()
    real_cid, meta_dur, title, desc = resolve_bili_meta(bvid, cid=cid)
    vid_path, _ = fetch_bili_dash_streams(bvid, real_cid, need_audio=False)
    duration = float(meta_dur) if meta_dur > 0 else probe_duration(ffmpeg_exe, vid_path)
    budget = adaptive_frame_budget(duration, max_frames)

    selected, scene_cuts = select_smart_timestamps(
        ffmpeg_exe=ffmpeg_exe,
        video_path=vid_path,
        duration=duration,
        desc=desc,
        explicit_pts=explicit_timestamps or [],
        max_frames=budget,
    )

    out_dir = HOT_ASSETS_ROOT / kb_id
    out_dir.mkdir(parents=True, exist_ok=True)
    if clean_old:
        for old_f in out_dir.glob('frame_*.webp'):
            try:
                os.chmod(old_f, 0o666)
                old_f.unlink()
            except OSError:
                pass
        old_m = out_dir / 'manifest.json'
        if old_m.is_file():
            try:
                os.chmod(old_m, 0o666)
            except OSError:
                pass

    frames = []
    for item in selected:
        t = float(item['t'])
        tag = fmt_ts_tag(t)
        fname = f'frame_{tag}.webp'
        out_fp = out_dir / fname
        if out_fp.is_file():
            try:
                os.chmod(out_fp, 0o666)
            except OSError:
                pass
        cmd = [
            ffmpeg_exe, '-y', '-hide_banner', '-loglevel', 'error',
            '-ss', f'{t:.2f}', '-i', str(vid_path),
            '-frames:v', '1',
            '-vf', "scale='min(1280,iw)':-2",
            '-c:v', 'libwebp', '-quality', '80', '-compression_level', '4',
            str(out_fp),
        ]
        r = subprocess.run(cmd, **_hidden_kw(timeout=30, text=True))
        if r.returncode == 0 and out_fp.is_file() and out_fp.stat().st_size > 1024:
            frames.append({
                'filename': fname,
                'rel_from_category': f'../assets/{kb_id}/{fname}',
                'abs_path': str(out_fp),
                'timestamp_sec': round(t, 2),
                'clock': fmt_ts_clock(t),
                'bili_jump_url': f'https://www.bilibili.com/video/{bvid}?t={int(round(t))}',
                'size_kb': round(out_fp.stat().st_size / 1024.0, 1),
                'quality_score': round(float(item.get('score', 0.0)), 3),
                'motion': round(float(item.get('motion', 0.0)), 4),
            })

    manifest = {
        'version': VERSION,
        'kb_id': kb_id,
        'bvid': bvid,
        'cid': real_cid,
        'title': title,
        'duration_sec': round(duration, 1),
        'scene_cuts_detected': scene_cuts,
        'generated_at': datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
        'frames': frames,
    }
    (out_dir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


def render_keyframes_markdown(manifest: dict) -> str:
    frames = manifest.get('frames') or []
    if not frames:
        return ''
    total_kb = round(sum(fr.get('size_kb', 0.0) for fr in frames), 1)
    lines = [
        '## 五、视频关键画面（热库 WebP 稳态抽帧，随知识库同步）',
        '',
        f'> 自动稳态抽帧 `{len(frames)}` 张（v2.0 智能去转场/去空白/视觉去重，合计 `{total_kb} KB` WebP），点击时间戳可直跳原视频对应位置。',
        '',
    ]
    for idx, fr in enumerate(frames, start=1):
        lines.append(f'### 画面 {idx} · [{fr["clock"]} 原视频直跳]({fr["bili_jump_url"]})（`{fr["size_kb"]} KB`）')
        lines.append(f'![{manifest.get("kb_id", "")} {fr["clock"]}]({fr["rel_from_category"]})')
        lines.append('')
    return '\n'.join(lines).strip() + '\n'


def clip_local_video(
    bvid: str,
    kb_id: str,
    start_ts: str,
    end_ts: str,
    *,
    cid: int | None = None,
) -> dict:
    """Save a crisp playable MP4 clip into local cold storage KnowledgeBase/_media_local/<KB-ID>/."""
    ffmpeg_exe = find_ffmpeg()
    real_cid, meta_dur, title, _desc = resolve_bili_meta(bvid, cid=cid)
    vid_path, aud_path = fetch_bili_dash_streams(bvid, real_cid, need_audio=True)

    s_sec = parse_timestamp_sec(start_ts)
    e_sec = parse_timestamp_sec(end_ts)
    if meta_dur > 0:
        e_sec = min(e_sec, float(meta_dur))
    if e_sec <= s_sec:
        raise ValueError(f'结束时间必须大于开始时间: {start_ts} -> {end_ts}')

    out_dir = COLD_MEDIA_ROOT / kb_id
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = f'clip_{fmt_ts_tag(s_sec)}_{fmt_ts_tag(e_sec)}.mp4'
    out_fp = out_dir / fname

    inputs = ['-ss', f'{s_sec:.2f}', '-to', f'{e_sec:.2f}', '-i', str(vid_path)]
    if aud_path is not None:
        inputs.extend(['-ss', f'{s_sec:.2f}', '-to', f'{e_sec:.2f}', '-i', str(aud_path)])

    cmd_copy = [
        ffmpeg_exe, '-y', '-hide_banner', '-loglevel', 'error',
        *inputs, '-c', 'copy', '-movflags', '+faststart', str(out_fp),
    ]
    r = subprocess.run(cmd_copy, **_hidden_kw(timeout=90, text=True))
    mode = 'stream_copy'
    if r.returncode != 0 or not out_fp.is_file() or out_fp.stat().st_size < 4096:
        cmd_re = [
            ffmpeg_exe, '-y', '-hide_banner', '-loglevel', 'error',
            *inputs, '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
            '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', str(out_fp),
        ]
        r2 = subprocess.run(cmd_re, **_hidden_kw(timeout=180, text=True))
        if r2.returncode != 0 or not out_fp.is_file():
            raise RuntimeError(f'ffmpeg clip failed: {r2.stderr[-300:]}')
        mode = 'h264_reencode'

    return {
        'kb_id': kb_id,
        'bvid': bvid,
        'title': title,
        'start': fmt_ts_clock(s_sec),
        'end': fmt_ts_clock(e_sec),
        'mode': mode,
        'abs_path': str(out_fp),
        'size_mb': round(out_fp.stat().st_size / (1024 * 1024), 2),
        'bili_jump_url': f'https://www.bilibili.com/video/{bvid}?t={int(round(s_sec))}',
    }


def main() -> int:
    ap = argparse.ArgumentParser(description='知识库多媒体分层工具 v2.0（稳态高信息量关键帧 + 本地冷库切片）')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_kf = sub.add_parser('keyframes', help='提取热库 WebP 关键帧')
    p_kf.add_argument('--bvid', required=True)
    p_kf.add_argument('--kb-id', required=True)
    p_kf.add_argument('--cid', type=int, default=None)
    p_kf.add_argument('--max-frames', type=int, default=0, help='最大抽帧数（0=按时长自适应：短5/中7/长9）')
    p_kf.add_argument('--timestamps', default='', help='逗号分隔指定时间戳，如 00:08,00:25')
    p_kf.add_argument('--clean', action='store_true', help='重抽前清理该条目旧 frame_*.webp')
    p_kf.add_argument('--print-md', action='store_true', help='仅输出 Markdown 嵌入块')

    p_cl = sub.add_parser('clip', help='截取本地冷库 MP4 片段（绝不推云端）')
    p_cl.add_argument('--bvid', required=True)
    p_cl.add_argument('--kb-id', required=True)
    p_cl.add_argument('--start', required=True, help='开始时间如 00:15')
    p_cl.add_argument('--end', required=True, help='结束时间如 00:45')
    p_cl.add_argument('--cid', type=int, default=None)

    args = ap.parse_args()
    if args.cmd == 'keyframes':
        exp = [parse_timestamp_sec(x) for x in args.timestamps.split(',') if x.strip()]
        manifest = extract_webp_keyframes(
            bvid=args.bvid,
            kb_id=args.kb_id,
            cid=args.cid,
            explicit_timestamps=exp,
            max_frames=args.max_frames,
            clean_old=args.clean,
        )
        if args.print_md:
            print(render_keyframes_markdown(manifest))
        else:
            print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'clip':
        res = clip_local_video(
            bvid=args.bvid,
            kb_id=args.kb_id,
            start_ts=args.start,
            end_ts=args.end,
            cid=args.cid,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())
