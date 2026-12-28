# agent-workbench-kit

A lightweight, local-first **Multi-Agent Workbench + Governance + Dual-Track Lead Radar + Knowledge Base Toolkit** (zero heavy frameworks).

## Modules

- `workbench/`: Mobile + Desktop PWA approval workbench (`server.py`, `a2ui.py`, `a2ui.js`) with Google A2UI whitelisted dynamic cards, remote natural-language task submission, and authenticated KB reader.
- `lead_radar/`: Zero-dependency Dual-Track AI Lead Radar (`v1.3.1`) with public/budget-capped multi-source ingestion (Upwork, GitHub Issues, Reddit targeted subreddits, Eleduck, V2EX, Discourse, Google Search, X, Zhihu), deterministic anti-ad & KOL filtering, LLM `poster_role` demand-vs-supply gate, Base64 public contact extraction, cross-post deduplication, and SQLite WAL status-preserving sync.
- `tools/`: Deterministic, budget-capped (`X-Max-Price` + `--budget`) DataXAPI tools:
  - `datax_research_fetch.py`: Multi-platform social & freelance demand fetcher.
  - `datax_bilibili_fetch.py`: Anti-rate-limit Bilibili metadata + async transcript + top comments fetcher.
  - `geo_visibility_check.py`: Multi-engine AI search GEO visibility auditor (ChatGPT, Gemini, Perplexity, Doubao, DeepSeek, Zhihu Zhida via async 202 jobs + free polling).
- `governance/`: Task complexity routing & reusable lessons registry (`task_governance.py`).
- `runtime/`: Cross-process directory locks & Git worktree isolation guard (`worktree_guard.py`).
- `kb_tools/`:
  - `kb_gatekeeper.py`: Immutable Markdown KB gatekeeper, sensitive-word blocker, zero-dependency HTML renderer, and read-only lock.
  - `kb_search.py`: Full-text IDF keyword search with line-number snippet extraction and LLM Wiki priority routing.
  - `kb_media_tools.py`: v2.0 settled high-information WebP keyframe extractor (anti-transition glare, blank-slide filtering, visual dedup) + local cold video clipper.
- `tests/`: Automated unit & HTTP regression tests (`test_lead_radar.py`, `test_remote_tasks_v1.py`, `test_workbench_m3.py`, `test_task_governance.py`, `test_worktree_guard.py`).

## Quick Start

```bash
cp .env.example .env
# Edit .env with your own token & keys
pytest tests/test_lead_radar.py tests/test_task_governance.py tests/test_worktree_guard.py -v
python workbench/server.py
```
