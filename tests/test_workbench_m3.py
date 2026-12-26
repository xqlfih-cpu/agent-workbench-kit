"""Workbench M3 (v1.8.0) 自动化验收测试：PWA 外壳 + Google A2UI 8 类白名单插槽 + 安全红线。"""
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path

PROJ_ROOT = Path(__file__).resolve().parent.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

from workbench import a2ui
from workbench import server as wb

STATIC_DIR = PROJ_ROOT / "workbench" / "static"


class WorkbenchM3UnitTests(unittest.TestCase):
    def test_a2ui_all_eight_components_and_security_sanitization(self):
        raw = {
            "surface_id": "surf-demo-01",
            "title": "调研结论对比",
            "subtitle": "自动生成",
            "components": [
                {
                    "type": "Card",
                    "title": "核心结论",
                    "subtitle": "只读摘要",
                    "badge": "HOLD",
                    "children": [
                        {"type": "Metric", "label": "建议", "value": "HOLD", "delta": "需补证据", "tone": "warning"},
                        {"type": "Metric", "label": "越界tone", "value": "10", "tone": "evil-red"},
                        {"type": "Badge", "text": "AI 辅助", "tone": "info"},
                        {"type": "Table", "columns": ["方案", "成本"], "rows": [["A", "0"], ["B", "10"]], "highlightRow": 0},
                        {"type": "Diff", "filename": "rule.md", "before": "old line\nsame", "after": "new line\nsame"},
                        {"type": "Alert", "tone": "destructive", "title": "红线", "body": "严禁越权"},
                        {
                            "type": "Form",
                            "form_id": "budget_confirm",
                            "submit_label": "提交确认",
                            "fields": [
                                {"name": "cap", "type": "number", "label": "上限", "value": "5"},
                                {"name": "mode", "type": "select", "label": "模式", "options": ["A", "B"], "value": "A"},
                                {"name": "agree", "type": "checkbox", "label": "确认", "value": True},
                                {"name": "bad_kind", "type": "password", "label": "被过滤"},
                            ],
                        },
                        {
                            "type": "ActionBar",
                            "actions": [
                                {"id": "a1", "label": "带入画布", "variant": "primary", "receiptType": "OPEN_CANVAS", "payload": {"report_name": "demo.md", "evil": "x"}},
                                {"id": "a2", "label": "危险动作", "variant": "destructive", "receiptType": "EXEC_SHELL", "payload": {"cmd": "rm -rf"}},
                                {"id": "a3", "label": "收起", "variant": "ghost", "receiptType": "DISMISS_SURFACE"},
                            ],
                        },
                        {"type": "Script", "src": "https://evil.example/x.js", "body": "<script>alert(1)</script>"},
                    ],
                }
            ],
        }
        clean = a2ui.sanitize_a2ui_surface(raw)
        self.assertEqual(clean["surface_id"], "surf-demo-01")
        card = clean["components"][0]
        self.assertEqual(card["type"], "Card")
        children = card["children"]
        types = [c["type"] for c in children]
        self.assertEqual(types, ["Metric", "Metric", "Badge", "Table", "Diff", "Alert", "Form", "ActionBar", "Alert"])
        # 非法 tone 降级 neutral
        self.assertEqual(children[1]["tone"], "neutral")
        # Form 仅保留合法 3 字段
        self.assertEqual([f["name"] for f in children[6]["fields"]], ["cap", "mode", "agree"])
        # ActionBar 过滤非法 receiptType 与越界 payload 字段
        acts = children[7]["actions"]
        self.assertEqual([a["receiptType"] for a in acts], ["OPEN_CANVAS", "DISMISS_SURFACE"])
        self.assertEqual(acts[0]["payload"], {"report_name": "demo.md"})
        # 未知组件 Script 降级为只读 Alert
        self.assertEqual(children[8]["type"], "Alert")
        self.assertEqual(children[8]["tone"], "info")

    def test_extract_a2ui_from_text_handles_valid_and_broken_json(self):
        md = (
            "先看文字结论。\n\n"
            "```a2ui\n"
            '{"surface_id":"s1","title":"对比卡","components":[{"type":"Alert","tone":"info","title":"提示","body":"有效"}]}\n'
            "```\n\n"
            "```a2ui\n"
            "{broken json\n"
            "```\n"
            "结尾说明。"
        )
        clean_md, surfaces = a2ui.extract_a2ui_from_text(md)
        self.assertEqual(len(surfaces), 1)
        self.assertEqual(surfaces[0]["surface_id"], "s1")
        self.assertIn("先看文字结论", clean_md)
        self.assertIn("{broken json", clean_md)
        self.assertIn("结尾说明", clean_md)

    def test_build_report_a2ui_surface_extracts_metrics_table_alert_and_actions(self):
        report_md = (
            "# 某项目需求验证调研报告\n\n"
            "最终建议：HOLD\n\n"
            "当前定位为 AI 辅助（AI-Enabled），因离线确定性要求。\n\n"
            "## 方案对比\n"
            "| 方案 | 成本 | 风险 |\n"
            "|---|---|---|\n"
            "| 方案 A | 低 | 低 |\n"
            "| 方案 B | 高 | 中 |\n\n"
            "## 风险与红线\n"
            "- 缺少真实外部付费证据，禁止贸然立项。\n"
            "- 需严守隐私隔离红线。\n"
        )
        surf = a2ui.build_report_a2ui_surface("2026-12-16_demo.md", report_md)
        self.assertTrue(surf.get("components"))
        card = surf["components"][0]
        self.assertEqual(card["type"], "Card")
        child_types = {c["type"] for c in card.get("children", [])}
        self.assertIn("Metric", child_types)
        self.assertIn("Table", child_types)
        self.assertIn("ActionBar", child_types)
        action_bar = next(c for c in card["children"] if c["type"] == "ActionBar")
        receipt_types = {a["receiptType"] for a in action_bar["actions"]}
        self.assertIn("OPEN_CANVAS", receipt_types)
        self.assertIn("DISMISS_SURFACE", receipt_types)

    def test_report_a2ui_strips_markdown_and_ignores_date_metadata(self):
        audit_md = (
            "# `<WORKSPACE_ROOT>` 全工作区项目「AI Native 程度 + UI 资产库 v2.1」审计报告\n\n"
            "> **审计日期**：2026-12-15\n"
            "> **隐私合规**：零触碰涉密目录\n\n"
            "| 项目 | 状态 | 定级 |\n"
            "|---|---|---|\n"
            "| **1. `lieny_studio`** | P0 · 封版<br>待客 | **初级真 AI Native** |\n"
        )
        surf = a2ui.build_report_a2ui_surface("2026-12-15_audit.md", audit_md)
        card = surf["components"][0]
        self.assertNotIn("`", card["title"])
        self.assertNotIn("**", card["title"])
        metrics = {c["label"]: str(c["value"]) for c in card["children"] if c["type"] == "Metric"}
        self.assertNotIn("审计日期", metrics["AI Native 定位"])
        table = next(c for c in card["children"] if c["type"] == "Table")
        flat_cells = " ".join(cell for row in table["rows"] for cell in row)
        self.assertNotIn("**", flat_cells)
        self.assertNotIn("`", flat_cells)
        self.assertNotIn("<br>", flat_cells)
        self.assertIn("lieny_studio", flat_cells)

    def test_report_verdict_not_overwritten_by_conditional_go_clause(self):
        md = (
            "最终建议：HOLD\n\n"
            "# 内容生产审核发布闭环 — 需求验证画布调研报告\n\n"
            "### 4.4 达标线（只决定「是否允许单段验证」，不等于 GO）\n\n"
            "## 5. 最终拍板建议（GO / HOLD / KILL）\n\n"
            "最终建议：HOLD\n\n"
            "- **重新评估为「单段 GO」**：完成 7 天实验后再议。\n"
        )
        self.assertEqual(a2ui.extract_report_verdict(md), "HOLD")
        surf = a2ui.build_report_a2ui_surface("2026-12-15_hold.md", md)
        card = surf["components"][0]
        metrics = {c["label"]: c["value"] for c in card["children"] if c["type"] == "Metric"}
        self.assertEqual(metrics["推荐结论"], "HOLD")
        self.assertEqual(card["badge"]["text"], "HOLD")

    def test_secretary_empty_stdout_with_rc0_auth_error_surfaces_message(self):
        from unittest.mock import patch, MagicMock
        with tempfile.TemporaryDirectory() as td:
            chat_p = Path(td) / "chat.json"
            chat_p.write_text(json.dumps({"session_id": "", "messages": []}), encoding="utf-8")
            orig_cf = wb.SECRETARY_CHAT_FILE
            wb.SECRETARY_CHAT_FILE = str(chat_p)
            try:
                fake_proc = MagicMock()
                fake_proc.returncode = 0
                fake_proc.stdout = b""
                fake_proc.stderr = b"Authentication required. Please use /login command to sign in to your account\n"
                with patch.object(wb.subprocess, "run", return_value=fake_proc):
                    wb._run_secretary_turn_bg("测试提问", "", "deepseek-v4.1-flash")
                saved = json.loads(chat_p.read_text(encoding="utf-8"))
                msg = saved["messages"][-1]
                self.assertEqual(msg["status"], "error")
                self.assertIn("登录态已过期", msg["text"])
            finally:
                wb.SECRETARY_CHAT_FILE = orig_cf


class WorkbenchM3HttpAndRedlineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "_dispatch" / "01_可行性报告").mkdir(parents=True, exist_ok=True)
        (self.root / "_dispatch" / "01_可行性报告" / "2026-12-16_test_report.md").write_text(
            "# 测试调研报告\n\n最终建议：GO\n\n| 项 | 值 |\n|---|---|\n| 成本 | 低 |\n\n## 风险\n- 注意控制节奏。\n",
            encoding="utf-8",
        )
        self.orig_token = wb.AUTH_TOKEN
        self.orig_chat_file = wb.SECRETARY_CHAT_FILE
        wb.AUTH_TOKEN = "test-secret-token-for-m3-verification"
        self.chat_file = self.root / "chat.json"
        self.chat_file.write_text(
            json.dumps({
                "session_id": "sess-1",
                "selected_model": "",
                "messages": [
                    {
                        "id": "m1",
                        "role": "assistant",
                        "text": "结论如下。\n```a2ui\n{\"surface_id\":\"chat-1\",\"components\":[{\"type\":\"Badge\",\"text\":\"通过\",\"tone\":\"success\"}]}\n```",
                        "ts": "2026-12-16T00:40:00+08:00",
                        "status": "ok",
                    }
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        wb.SECRETARY_CHAT_FILE = str(self.chat_file)
        self.srv = wb.create_server("127.0.0.1", 0, data_root=str(self.root))
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        wb.AUTH_TOKEN = self.orig_token
        wb.SECRETARY_CHAT_FILE = self.orig_chat_file
        self.tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, hdrs, raw

    def _login_cookie(self):
        st, hdrs, _ = self._req(
            "POST",
            "/api/login",
            json.dumps({"token": wb.AUTH_TOKEN}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(st, 200)
        sc = hdrs.get("set-cookie", "")
        self.assertIn(wb.COOKIE_NAME + "=", sc)
        return sc.split(";", 1)[0]

    def test_pwa_static_routes_and_headers(self):
        st, _, raw = self._req("GET", "/api/health")
        self.assertEqual(st, 200)
        health = json.loads(raw.decode("utf-8"))
        self.assertEqual(health["version"], wb.VERSION)

        st, hdrs, raw = self._req("GET", "/manifest.webmanifest")
        self.assertEqual(st, 200)
        self.assertIn("application/manifest+json", hdrs.get("content-type", ""))
        man = json.loads(raw.decode("utf-8"))
        self.assertEqual(man["start_url"], "./")
        self.assertEqual(man["scope"], "./")

        st, hdrs, raw = self._req("GET", "/sw.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", hdrs.get("content-type", ""))
        self.assertIn("no-cache", hdrs.get("cache-control", ""))
        sw_text = raw.decode("utf-8")
        self.assertIn("/api/", sw_text)

        for icon_path, expected_prefix in [
            ("/icon-192.png", b"\x89PNG\r\n\x1a\n"),
            ("/icon-512.png", b"\x89PNG\r\n\x1a\n"),
            ("/icon.svg", b"<svg"),
        ]:
            st, _, raw = self._req("GET", icon_path)
            self.assertEqual(st, 200, icon_path)
            self.assertTrue(raw.lstrip().startswith(expected_prefix), icon_path)

        st, hdrs, _ = self._req("GET", "/a2ui.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", hdrs.get("content-type", ""))

    def test_a2ui_endpoints_auth_report_and_secretary_surfaces(self):
        # 未登录拦 401
        st, _, _ = self._req(
            "POST",
            "/api/a2ui/validate",
            json.dumps({"surface": {"components": []}}).encode("utf-8"),
            {"Content-Type": "application/json"},
        )
        self.assertEqual(st, 401)

        cookie = self._login_cookie()
        st, _, raw = self._req(
            "POST",
            "/api/a2ui/validate",
            json.dumps({"surface": {"surface_id": "v1", "components": [{"type": "UnknownX", "body": "hi"}]}}).encode("utf-8"),
            {"Content-Type": "application/json", "Cookie": cookie},
        )
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["surface_id"], "v1")
        self.assertEqual(data["components"][0]["type"], "Alert")

        # 调研报告自动带 a2ui_surface
        st, _, raw = self._req("GET", "/api/report?name=2026-12-16_test_report.md", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        rep = json.loads(raw.decode("utf-8"))
        self.assertIn("a2ui_surface", rep)
        self.assertTrue(rep["a2ui_surface"]["components"])

        # 秘书消息自动带 a2ui_surfaces 且不破坏原文件
        st, _, raw = self._req("GET", "/api/secretary/messages", headers={"Cookie": cookie})
        self.assertEqual(st, 200)
        msgs = json.loads(raw.decode("utf-8"))["messages"]
        self.assertEqual(len(msgs[0]["a2ui_surfaces"]), 1)
        self.assertEqual(msgs[0]["a2ui_surfaces"][0]["surface_id"], "chat-1")
        self.assertIn("```a2ui", self.chat_file.read_text(encoding="utf-8"))

    def test_ui_and_security_redlines(self):
        a2ui_js = (STATIC_DIR / "a2ui.js").read_text(encoding="utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function"):
            self.assertNotIn(forbidden, a2ui_js, f"a2ui.js 禁止出现 {forbidden}")

        for fname in ("desktop.html", "mobile.html", "a2ui.js"):
            txt = (STATIC_DIR / fname).read_text(encoding="utf-8")
            self.assertNotRegex(txt, r"https?://(?:cdn|unpkg|jsdelivr|fonts\.googleapis)", f"{fname} 禁止外部 CDN")
            self.assertNotRegex(txt, r"(?:linear|radial|conic)-gradient\s*\(", f"{fname} 禁止 CSS 渐变")
            # 检查 CSS 样式块零 hex/rgb/hsl 字面量
            for sm in re.finditer(r"<style[^>]*>(.*?)</style>", txt, re.S):
                css_block = sm.group(1)
                self.assertNotRegex(css_block, r"#[0-9a-fA-F]{3,8}\b", f"{fname} style 禁止 hex 颜色")
                self.assertNotRegex(css_block, r"\b(?:rgb|rgba|hsl|hsla)\s*\(", f"{fname} style 禁止 rgb/hsl 颜色")


if __name__ == "__main__":
    unittest.main()
