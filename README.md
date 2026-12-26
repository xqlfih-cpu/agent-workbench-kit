# agent-workbench-kit

A lightweight, local-first **Multi-Agent Workbench + Governance + Knowledge Base Toolkit** (zero heavy frameworks).

## Modules

- `workbench/`: Mobile + Desktop PWA approval workbench (`server.py`, `a2ui.py`, `a2ui.js`) with Google A2UI whitelisted dynamic cards, remote natural-language task submission, and authenticated KB reader.
- `governance/`: Task complexity routing & reusable lessons registry (`task_governance.py`).
- `runtime/`: Cross-process directory locks & Git worktree isolation guard (`worktree_guard.py`).
- `kb_tools/`:
  - `kb_gatekeeper.py`: Immutable Markdown KB gatekeeper, sensitive-word blocker, zero-dependency HTML renderer, and read-only lock.
  - `kb_search.py`: Full-text IDF keyword search with line-number snippet extraction and LLM Wiki priority routing.
  - `kb_media_tools.py`: v2.0 settled high-information WebP keyframe extractor (anti-transition glare, blank-slide filtering, visual dedup) + local cold video clipper.
- `tests/`: Automated unit & HTTP regression tests.

## Quick Start

```bash
cp .env.example .env
# Edit .env with your own token & keys
python -m unittest tests.test_workbench_m3 -v
python workbench/server.py
```
