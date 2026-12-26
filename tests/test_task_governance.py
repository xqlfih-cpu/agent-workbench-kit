"""Regression tests for the SYN-01 Python API and CLI."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from governance.task_governance import (
    assess_task,
    capture_lesson,
    export_memory_markdown,
    list_lessons,
    render_ticket,
    retire_lesson,
    summarize_governance,
    verify_lesson,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLI = PROJECT_ROOT / "governance" / "task_governance.py"


class AssessmentTests(unittest.TestCase):
    def test_modes_and_resource_limits(self):
        cases = (
            ({"files_count": 2, "est_rounds": 2}, "DIRECT_HUB", "brain_hub",
             "Antigravity", 1, 1.0, False),
            ({"files_count": 1, "task_type": "batch"}, "DEEPSEEK_BATCH",
             "deepseek_sub", "deepseek-flash", 1, 0.35, False),
            ({"files_count": 4, "coupling": "low", "batch_items": 5}, "DEEPSEEK_BATCH",
             "deepseek_sub", "deepseek-flash", 1, 0.35, False),
            ({"files_count": 4, "coupling": "high"}, "CODEX_SOLO", "codex_dev",
             "gpt-6.2-sol", 1, 1.35, False),
            ({"files_count": 4, "coupling": "low"}, "PARALLEL_WORKTREE",
             "codex_parallel", "gpt-6.2-sol", 2, 2.4, True),
            ({"files_count": 2, "est_rounds": 3, "risk_level": "high"}, "CODEX_SOLO",
             "codex_dev", "gpt-6.3-astra", 1, 1.35, True),
            ({"files_count": 6, "task_type": "refactor"}, "CODEX_SOLO",
             "codex_dev", "gpt-6.3-astra", 1, 1.35, True),
            ({"files_count": 0, "task_type": "research"}, "RESEARCH_ONLINE",
             "wb_a_online_search", "deepseek-v4.1-flash (联网)", 1, 0.6, False),
        )
        for options, mode, engine, model, limit, multiplier, gate in cases:
            with self.subTest(options=options):
                actual = assess_task(**options)
                self.assertEqual(actual["mode"], mode)
                self.assertEqual(actual["recommended_engine"], engine)
                self.assertEqual(actual["recommended_model"], model)
                self.assertEqual(actual["max_parallel"], limit)
                self.assertLessEqual(actual["max_parallel"], 2)
                self.assertEqual(actual["token_multiplier"], multiplier)
                self.assertIs(actual["needs_review_gate"], gate)
                self.assertGreaterEqual(len(actual["reasons"]), 2)
                if mode == "DEEPSEEK_BATCH":
                    self.assertEqual(actual["recommended_effort"], "none")
                else:
                    self.assertIn(actual["recommended_effort"], ("low", "medium", "high"))
                self.assertTrue(actual["task_tree"])
                self.assertIn("dispatch_prompt", actual)
                self.assertIn("cli_command", actual)
        high_res = assess_task(
            files_count=6, coupling="high", est_rounds=3,
            task_type="refactor", risk_level="high",
            task_title="核心评分重构", project_name="career_intel_agent",
        )
        actions = [n["action"] for n in high_res["task_tree"]]
        self.assertEqual(actions, ["PARALLEL", "MERGE", "ISOLATE", "HUMAN_GATE"])
        self.assertTrue(high_res["needs_blind_review"])
        self.assertTrue(high_res["needs_blind_proposal"])
        self.assertIn("核心评分重构", high_res["dispatch_prompt"])
        self.assertIn("dispatch_codex.py", high_res["cli_command"])

    def test_rejects_invalid_parameters(self):
        for options in (
            {"coupling": "invalid"}, {"task_type": "invalid"},
            {"risk_level": "invalid"}, {"files_count": -1},
            {"est_rounds": 0}, {"batch_items": -1}, {"files_count": True},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                assess_task(**{"files_count": 3, **options})


class LessonTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=PROJECT_ROOT / "tests")
        self.addCleanup(temporary.cleanup)
        self.store = Path(temporary.name) / "nested" / "lessons.json"

    def capture(self, project, symptom, severity="P2", **details):
        return capture_lesson(
            project, "test", severity, symptom, store_path=self.store, **details
        )

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(CLI), *map(str, args)],
            cwd=PROJECT_ROOT, capture_output=True, encoding="utf-8",
        )

    def test_capture_merges_and_fills_fields(self):
        first = self.capture("项目A", "ＡＰＩ   超时")
        merged = self.capture("项目a", "api 超时", root_cause="连接超时")
        self.assertRegex(first["lesson_id"], r"^LSN-\d{8}-[0-9A-F]{4}$")
        self.assertEqual(first["hit_count"], 1)
        self.assertEqual(first["status"], "ACTIVE")
        self.assertEqual(merged["lesson_id"], first["lesson_id"])
        self.assertEqual(merged["created_at"], first["created_at"])
        self.assertGreaterEqual(merged["updated_at"], first["updated_at"])
        self.assertEqual(merged["root_cause"], "连接超时")
        self.assertEqual(merged["hit_count"], 2)
        self.assertEqual(list_lessons(self.store, project="项目a"), [merged])

    def test_verify_and_promote_without_repeated_export(self):
        active = self.capture("项目A", "活跃异常")
        checked = self.capture("项目A", "已排查异常")
        verified = verify_lesson(checked["lesson_id"], self.store)
        self.assertEqual(verified["status"], "VERIFIED")
        with self.assertRaises(ValueError):
            verify_lesson("missing", self.store)
        exported = export_memory_markdown(self.store, mark_promoted=True)
        self.assertIn(active["lesson_id"], exported)
        self.assertNotIn(checked["lesson_id"], exported)
        exported = export_memory_markdown(self.store, only_active=False, mark_promoted=True)
        self.assertIn(checked["lesson_id"], exported)
        self.assertNotIn(active["lesson_id"], exported)
        self.assertNotIn("LSN-", export_memory_markdown(
            self.store, only_active=False, mark_promoted=True
        ))
        summary = summarize_governance(self.store)
        self.assertEqual(summary["promoted"], 2)
        self.assertEqual(summary["active"], 0)
        self.assertEqual(summary["verified"], 0)

    def test_ticket_includes_only_matching_active_lessons(self):
        matching = self.capture("项目A", "本项目回归", guard_rule="保留兼容检查")
        global_p0 = self.capture("项目B", "跨项目严重回归", severity="P0")
        unrelated = self.capture("项目B", "普通外部回归")
        verified = self.capture("项目A", "已验证回归", severity="P0")
        verify_lesson(verified["lesson_id"], self.store)

        ticket = render_ticket("增加治理接口", "项目a", "执行接口回归", 4,
                               coupling="low", store_path=self.store)
        for expected in (matching["lesson_id"], global_p0["lesson_id"], "保留兼容检查",
                         "PARALLEL_WORKTREE", "codex_parallel", "人工门禁", "客观验收命令"):
            self.assertIn(expected, ticket)
        for lesson in (unrelated, verified):
            self.assertNotIn(lesson["lesson_id"], ticket)

    def test_cli_json_and_invalid_inputs(self):
        assessed = self.cli("assess", "--files", 4, "--coupling", "low", "--json")
        self.assertEqual(assessed.returncode, 0, assessed.stderr)
        self.assertEqual(json.loads(assessed.stdout)["mode"], "PARALLEL_WORKTREE")
        captured = self.cli("capture", "--store", self.store, "--project", "项目A",
                            "--category", "test", "--severity", "P1", "--symptom", "超时")
        self.assertEqual(captured.returncode, 0, captured.stderr)
        summary = self.cli("--store", self.store, "summary", "--json")
        self.assertEqual(summary.returncode, 0, summary.stderr)
        data = json.loads(summary.stdout)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["active"], 1)
        self.assertEqual(data["by_category"], {"test": 1})
        self.assertEqual(data["by_severity"], {"P1": 1})
        self.assertEqual(data["recent"], [json.loads(captured.stdout)])
        lesson_id = data["recent"][0]["lesson_id"]
        destination = self.store.parent / "工单.md"
        rendered = self.cli("render-ticket", "--store", self.store, "--title", "回归",
                            "--project", "项目A", "--goal", "覆盖超时",
                            "--files", 2, "--out", destination)
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn(lesson_id, destination.read_text(encoding="utf-8"))
        verified = self.cli("verify", "--store", self.store, "--lesson-id", lesson_id)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads(verified.stdout)["status"], "VERIFIED")

        rejected = self.cli("assess", "--files", -1, "--json")
        self.assertEqual(rejected.returncode, 2, rejected.stderr)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("files_count", rejected.stderr)

    def test_retire_lesson_excludes_from_ticket_and_reactivates_on_recurrence(self):
        """KB-02-049 Harness 消融退场：退场规则不注入新工单，若同类故障复发则自动重新激活。"""
        lesson = self.capture("项目A", "旧模型格式补丁", severity="P0", guard_rule="旧版补丁")
        lid = lesson["lesson_id"]
        retired = self.cli("retire", "--store", self.store, "--id", lid,
                           "--reason", "新模型已原生稳定遵循", "--model", "gpt-6.3")
        self.assertEqual(retired.returncode, 0, retired.stderr)
        retired_obj = json.loads(retired.stdout)
        self.assertEqual(retired_obj["status"], "RETIRED")
        self.assertEqual(retired_obj["retired_on_model"], "gpt-6.3")

        summary = summarize_governance(self.store)
        self.assertEqual(summary["retired"], 1)
        self.assertEqual(summary["active"], 0)
        ticket = render_ticket("常规任务", "项目A", "测试退场隔离", 2, store_path=self.store)
        self.assertNotIn(lid, ticket)
        self.assertNotIn(lid, export_memory_markdown(self.store, only_active=False, mark_promoted=True))

        # 双向断言：若同类问题在生产复发，capture_lesson 应自动将其从 RETIRED 重新激活为 ACTIVE
        reactivated = self.capture("项目A", "旧模型格式补丁", severity="P0")
        self.assertEqual(reactivated["lesson_id"], lid)
        self.assertEqual(reactivated["status"], "ACTIVE")
        self.assertEqual(reactivated["hit_count"], 2)
        self.assertNotIn("retired_reason", reactivated)


if __name__ == "__main__":
    unittest.main()
