import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJ_ROOT = Path(__file__).resolve().parent.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

from workbench import server as wb


class WorkbenchV16Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "_dispatch").mkdir(parents=True, exist_ok=True)
        self.orig_res_file = wb.CANVAS_RESEARCH_FILE
        self.orig_auto_file = wb.AUTO_RESEARCH_QUEUE_FILE
        wb.CANVAS_RESEARCH_FILE = str(self.root / "research_state.json")
        wb.AUTO_RESEARCH_QUEUE_FILE = str(self.root / "auto_research_queue.json")

    def tearDown(self):
        wb.CANVAS_RESEARCH_FILE = self.orig_res_file
        wb.AUTO_RESEARCH_QUEUE_FILE = self.orig_auto_file
        self.tmp.cleanup()

    def test_topology_meta_exposes_governance_ledger_and_auto_research(self):
        (self.root / "_dispatch" / "lessons_registry.json").write_text(
            json.dumps([
                {"lesson_id": "LSN-1", "project": "p1", "category": "shell", "severity": "P0",
                 "symptom": "codex stall", "guard_rule": "pass approval_policy=never", "status": "ACTIVE", "hit_count": 2},
                {"lesson_id": "LSN-2", "project": "p1", "category": "ui", "severity": "P1",
                 "symptom": "scrollbar", "guard_rule": "browser audit", "status": "PROMOTED_TO_MEMORY", "hit_count": 1},
            ], ensure_ascii=False),
            encoding="utf-8",
        )
        (self.root / "_dispatch" / "runtime_ledger.json").write_text(
            json.dumps({
                "updated_at": "2026-12-14T22:45:00+08:00",
                "parallel_slots": {"used": 1, "max": 2, "available": 1, "status": "OK"},
                "workers": [{"lock_id": "LK-1", "project": "synergy_syn_03", "light": "GREEN"}],
                "ledger_by_project": [{"project": "synergy_syn_03", "agent_key": "codex_dev", "model": "gpt-6.2-sol", "runs": 1, "total_elapsed_sec": 90.0, "est_cost_cny": 0.0}],
                "summary": {"active_workers": 1, "idle_warnings": 0, "total_tracked_runs": 1, "total_est_cost_cny": 0.0},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        tm = wb.build_topology_meta(str(self.root))
        self.assertEqual(tm["governance"]["total"], 2)
        self.assertEqual(tm["governance"]["active"], 1)
        self.assertEqual(tm["governance"]["p0_count"], 1)
        self.assertEqual(tm["governance"]["promoted"], 1)
        self.assertEqual(tm["runtime_ledger"]["parallel_slots"]["used"], 1)
        self.assertEqual(tm["runtime_ledger"]["parallel_slots"]["max"], 2)
        self.assertTrue(tm["auto_research"]["enabled"])
        self.assertEqual(tm["auto_research"]["daily_cap"], wb.CANVAS_RESEARCH_DAILY_CAP)

    def test_auto_research_dedupe_and_daily_cap(self):
        r1 = wb.enqueue_auto_research(str(self.root), "IDEA-1", "测试点子1", start_worker=False)
        self.assertTrue(r1["enqueued"])
        r2 = wb.enqueue_auto_research(str(self.root), "IDEA-1", "测试点子1", start_worker=False)
        self.assertFalse(r2["enqueued"])
        self.assertEqual(r2["reason"], "DEDUPE_LOCKED")

        # Fill up remaining daily cap (10 total)
        for i in range(2, wb.CANVAS_RESEARCH_DAILY_CAP + 1):
            ri = wb.enqueue_auto_research(str(self.root), f"IDEA-{i}", f"测试点子{i}", start_worker=False)
            self.assertTrue(ri["enqueued"], f"failed at {i}: {ri}")

        r_over = wb.enqueue_auto_research(str(self.root), "IDEA-OVER", "超限点子", start_worker=False)
        self.assertFalse(r_over["enqueued"])
        self.assertEqual(r_over["reason"], "DAILY_CAP_REACHED")

    def test_research_reconcile_self_heals_timeout_when_report_lands(self):
        rep_dir = self.root / "_dispatch" / "01_可行性报告"
        rep_dir.mkdir(parents=True, exist_ok=True)
        fname = "2026-12-15_内容生产审核发布闭环_分阶段联用_画布调研.md"
        (rep_dir / fname).write_text(
            "# 内容生产审核发布闭环 — 需求验证画布调研报告\n"
            "## 1. 目标人群与聚集地\n- 独立创作者\n"
            "## 2. 高频痛点与真实外部证据\n- 平台审核频繁退稿，测试数据超过 20 字的真实外部抱怨证据说明。\n"
            "## 5. 最终拍板建议\n最终建议：HOLD\n",
            encoding="utf-8",
        )
        wb._save_research_store({
            "state": "error",
            "job_id": "RES-20261215-130908",
            "title": "内容生产审核发布闭环（分阶段联用）",
            "model": "deepseek-v4.1-flash",
            "started_at": "2026-12-15T13:09:08+08:00",
            "started_ts": 1000.0,
            "elapsed_sec": 300.1,
            "report_name": "",
            "draft": None,
            "summary": "",
            "error": "超时",
            "today_date": "2026-12-15",
            "today_count": 1,
            "daily_cap": 10,
        })
        healed = wb.get_reconciled_research_status(str(self.root))
        self.assertEqual(healed["state"], "done")
        self.assertEqual(healed["report_name"], fname)
        self.assertEqual(healed["error"], "")
        self.assertIsInstance(healed["draft"], dict)
        self.assertEqual(healed["draft"]["suggested_verdict"], "HOLD")


if __name__ == "__main__":
    unittest.main()
