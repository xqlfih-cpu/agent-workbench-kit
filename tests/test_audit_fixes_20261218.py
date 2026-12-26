# -*- coding: utf-8 -*-
"""2026-12-18 GPT-6.3 全工作区审查修复验收测试套件（完全隔离，不触碰正式数据）。

覆盖：
- H1: KnowledgeBase/tools/kb_gatekeeper.py 审批三哈希绑定 + 文档锁 + audit 忽略 .locks
- H2: _dispatch/board_dispatcher.py demand_canvases.json 损坏防覆盖 + 保留回执 + 恢复后单次插入
- M1: 评论掘金项目/scripts/run_weekly.sh 两段退出码汇总 + 日志写失败非零退出（实跑 Git Bash）
- M2: Lieny server.py check_license 429/503/401 瞬态/配置错误不落入 activate 且保留 instance_id
- M3: microcapsule-analyzer/batch.py export_batch_csv 固定双单位列 + 重复性表独立单位列（四批标定）
"""

import csv
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE = Path(r"<WORKSPACE_ROOT>")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _find_git_bash() -> str:
    candidates = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        shutil.which("bash") or "",
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise FileNotFoundError("未找到 bash.exe（Git Bash）")


def _to_posix(win_path: str) -> str:
    p = win_path.replace("\\", "/")
    if len(p) >= 2 and p[1] == ":":
        return "/" + p[0].lower() + p[2:]
    return p


class TestH1KbGatekeeper(unittest.TestCase):
    """H1: 知识库审批防漂移、文档锁与并行提案防护。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_h1_kb_"))
        self.kb = _load_module("kb_gatekeeper_test", WORKSPACE / "KnowledgeBase" / "tools" / "kb_gatekeeper.py")
        self.formal = self.tmp / "00_正式库"
        self.staging = self.tmp / "01_待审新增"
        self.pending = self.tmp / "02_待批修改_人工审批"
        self.versions = self.tmp / "03_历史版本"
        self.html = self.tmp / "_html"
        for d in (self.formal / "01_方法论", self.staging, self.pending, self.versions, self.html):
            d.mkdir(parents=True, exist_ok=True)
        self.kb.KB_ROOT = str(self.tmp)
        self.kb.FORMAL = str(self.formal)
        self.kb.STAGING = str(self.staging)
        self.kb.PENDING = str(self.pending)
        self.kb.VERSIONS = str(self.versions)
        self.kb.HTML_MIRROR = str(self.html)
        self.kb.INDEX_JSON = str(self.tmp / "kb_catalog.json")
        self.kb.AUDIT_LOG = str(self.tmp / "kb_audit.jsonl")
        self.kb.render_html = lambda md_path: str(self.html / "stub.html")
        self.kb.cmd_rebuild = lambda _args=None: None

        self.doc_rel = os.path.join("01_方法论", "sample.md")
        self.doc_abs = self.formal / "01_方法论" / "sample.md"
        self.doc_abs.write_text("# Title\noriginal\n", encoding="utf-8")

    def tearDown(self):
        # 解除可能存在的只读位再清理临时目录
        for root, _dirs, files in os.walk(self.tmp):
            for fn in files:
                try:
                    os.chmod(os.path.join(root, fn), 0o666)
                except OSError:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _propose(self, new_content: str, reason: str = "update"):
        draft = self.tmp / f"draft_{hashlib.md5(new_content.encode()).hexdigest()[:6]}.md"
        draft.write_text(new_content, encoding="utf-8")
        before = set(os.listdir(self.pending))
        self.kb.cmd_propose_edit(mock.Mock(original=str(self.doc_abs), newfile=str(draft), reason=reason))
        after = set(os.listdir(self.pending)) - before - {"_archived", ".locks"}
        self.assertEqual(len(after), 1)
        pid = next(iter(after))
        meta = json.loads((self.pending / pid / "proposal.json").read_text(encoding="utf-8"))
        return pid, meta

    def test_h1_normal_approve_writes_reviewed(self):
        pid, meta = self._propose("# Title\nreviewed\n", "normal edit")
        self.assertTrue(meta.get("original_sha256"))
        self.assertTrue(meta.get("newfile_sha256"))
        self.assertTrue(meta.get("diff_sha256"))
        ok, msg = self.kb._execute_edit_approve(
            pid,
            "unit-test",
            expected_diff_sha=meta["diff_sha256"],
            expected_original_sha=meta["original_sha256"],
            expected_newfile_sha=meta["newfile_sha256"],
        )
        self.assertTrue(ok, msg)
        self.assertEqual(self.doc_abs.read_text(encoding="utf-8"), "# Title\nreviewed\n")
        self.assertFalse((self.pending / pid).exists())
        self.assertTrue((self.pending / "_archived" / pid).exists())

    def test_h1_tampered_staged_draft_blocked_and_preserved(self):
        pid, meta = self._propose("# Title\nreviewed\n", "will tamper draft")
        # 审阅后篡改待批稿（与原文件同名 sample.md）为 later_revision
        (self.pending / pid / self.doc_abs.name).write_text("# Title\nlater_revision\n", encoding="utf-8")
        ok, msg = self.kb._execute_edit_approve(pid, "unit-test", expected_diff_sha=meta["diff_sha256"])
        self.assertFalse(ok, f"篡改待批稿必须拦截: {msg}")
        self.assertEqual(self.doc_abs.read_text(encoding="utf-8"), "# Title\noriginal\n")
        self.assertTrue((self.pending / pid).exists(), "被拦截的待批目录应保留")

    def test_h1_modified_original_blocked_and_preserved(self):
        pid, meta = self._propose("# Title\nreviewed\n", "original drifts")
        self.doc_abs.write_text("# Title\noriginal_drifted\n", encoding="utf-8")
        ok, msg = self.kb._execute_edit_approve(pid, "unit-test", expected_diff_sha=meta["diff_sha256"])
        self.assertFalse(ok, f"原稿漂移必须拦截: {msg}")
        self.assertEqual(self.doc_abs.read_text(encoding="utf-8"), "# Title\noriginal_drifted\n")
        self.assertTrue((self.pending / pid).exists())

    def test_h1_two_parallel_proposals_second_blocked(self):
        pid_a, meta_a = self._propose("# Title\nversion_A\n", "proposal A")
        pid_b, meta_b = self._propose("# Title\nversion_B\n", "proposal B")
        ok_a, msg_a = self.kb._execute_edit_approve(pid_a, "unit-test", expected_diff_sha=meta_a["diff_sha256"])
        self.assertTrue(ok_a, msg_a)
        self.assertEqual(self.doc_abs.read_text(encoding="utf-8"), "# Title\nversion_A\n")
        # 第二份并行提案基于旧 v0，必须被拦截且保留，不得冲掉 version_A
        ok_b, msg_b = self.kb._execute_edit_approve(pid_b, "unit-test", expected_diff_sha=meta_b["diff_sha256"])
        self.assertFalse(ok_b, f"并行旧提案 B 必须被拦截: {msg_b}")
        self.assertEqual(self.doc_abs.read_text(encoding="utf-8"), "# Title\nversion_A\n")
        self.assertTrue((self.pending / pid_b).exists())

    def test_h1_audit_ignores_locks_dir(self):
        # 触发一次文档锁创建 .locks 目录
        pid, meta = self._propose("# Title\nreviewed\n", "lock check")
        ok, msg = self.kb._execute_edit_approve(pid, "unit-test", expected_diff_sha=meta["diff_sha256"])
        self.assertTrue(ok, msg)
        self.assertTrue((self.pending / ".locks").is_dir())
        issues = self.kb.cmd_audit(None)
        lock_issues = [x for x in issues if ".locks" in x]
        self.assertEqual(lock_issues, [], f".locks 不应被 audit 报滞留: {issues}")


class TestH2BoardDispatcher(unittest.TestCase):
    """H2: demand_canvases.json 损坏时不得重建覆盖，保留源文件与回执，修复后单次写入。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_h2_dispatch_"))
        self._old_override = os.environ.get("DISPATCH_ROOT_OVERRIDE")
        os.environ["DISPATCH_ROOT_OVERRIDE"] = str(self.tmp)
        self.bd = _load_module("board_dispatcher_test", WORKSPACE / "_dispatch" / "board_dispatcher.py")

        (self.tmp / "approvals" / "web-workbench").mkdir(parents=True, exist_ok=True)
        (self.tmp / "dispatch_board.json").write_text(
            json.dumps({"schema_version": 1, "max_active_dev": 5, "global_stop": False, "projects": []}, ensure_ascii=False),
            encoding="utf-8",
        )

    def tearDown(self):
        if self._old_override is None:
            os.environ.pop("DISPATCH_ROOT_OVERRIDE", None)
        else:
            os.environ["DISPATCH_ROOT_OVERRIDE"] = self._old_override
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_hold_receipt(self, app_id: str = "APP-20261218-HOLD-001") -> Path:
        receipt = {
            "approval_id": app_id,
            "kind": "DEMAND_CANVAS",
            "title": "测试需求画布",
            "verdict": "HOLD",
            "channel": "web-workbench",
            "approved_by": "owner",
            "target_person": "目标用户",
            "problem_desc": "核心痛点",
            "evidence_text": "超过二十个字符的一手访谈证据记录用于测试验证通过",
            "zero_code_experiment": "7天0代码实验",
            "kill_criteria": "止损条件",
            "note": "先观察",
        }
        fp = self.tmp / "approvals" / "web-workbench" / f"{app_id}.json"
        fp.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        return fp

    def test_h2_corrupted_file_preserves_bytes_and_receipt_then_recovers_once(self):
        corrupted = '{"items": [{"canvas_id": "old-1", "title": "旧画布"}]'  # 故意缺少末尾 }
        canvas_path = self.tmp / "demand_canvases.json"
        canvas_path.write_bytes(corrupted.encode("utf-8"))
        before_bytes = canvas_path.read_bytes()
        receipt_fp = self._write_hold_receipt("APP-20261218-HOLD-001")

        # 第一次核销：文件损坏 -> 必须中止并返回非零，原文件字节不变，回执未归档，审计记录 ERROR
        with self.assertRaises(SystemExit) as cm:
            self.bd.cmd_apply_approvals(None)
        self.assertEqual(cm.exception.code, 5)
        self.assertEqual(canvas_path.read_bytes(), before_bytes, "损坏源文件字节被篡改/覆盖！")
        self.assertTrue(receipt_fp.exists(), "失败回执被错误归档！")
        audit_lines = [json.loads(x) for x in (self.tmp / "board_audit.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        self.assertTrue(any(a.get("result") == "ERROR" and a.get("op") == "demand-canvas" for a in audit_lines))

        # 修复 JSON 后重试：旧记录保留 + 新记录精确插入一次 + 回执归档
        canvas_path.write_text(corrupted + "}", encoding="utf-8")
        self.bd.cmd_apply_approvals(None)
        self.assertFalse(receipt_fp.exists(), "修复后重试回执应正常归档")
        data = json.loads(canvas_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"]), 2)
        ids = {it["canvas_id"] for it in data["items"]}
        self.assertEqual(ids, {"old-1", "APP-20261218-HOLD-001"})

        # 再次调用不会重复插入
        self.bd.cmd_apply_approvals(None)
        data2 = json.loads(canvas_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data2["items"]), 2)

    def test_h2_missing_file_initializes_normally(self):
        canvas_path = self.tmp / "demand_canvases.json"
        self.assertFalse(canvas_path.exists())
        receipt_fp = self._write_hold_receipt("APP-20261218-HOLD-002")
        self.bd.cmd_apply_approvals(None)
        self.assertFalse(receipt_fp.exists())
        data = json.loads(canvas_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["canvas_id"], "APP-20261218-HOLD-002")

    def test_h2_invalid_schema_aborts_and_preserves_bytes(self):
        canvas_path = self.tmp / "demand_canvases.json"
        bad_schema = b'{"items": "not-a-list"}'
        canvas_path.write_bytes(bad_schema)
        receipt_fp = self._write_hold_receipt("APP-20261218-HOLD-003")
        with self.assertRaises(SystemExit) as cm:
            self.bd.cmd_apply_approvals(None)
        self.assertEqual(cm.exception.code, 5)
        self.assertEqual(canvas_path.read_bytes(), bad_schema)
        self.assertTrue(receipt_fp.exists())


class TestM1RunWeeklySh(unittest.TestCase):
    """M1: 评论掘金 run_weekly.sh 退出码约定（实跑 Git Bash）。"""

    SCRIPT = WORKSPACE / "评论掘金项目" / "scripts" / "run_weekly.sh"

    def setUp(self):
        self.bash = _find_git_bash()
        self.tmp = Path(tempfile.mkdtemp(prefix="test_m1_weekly_"))
        (self.tmp / "云端交付").mkdir(parents=True)
        (self.tmp / "lit").mkdir()
        (self.tmp / "news").mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_script(self, base_rc: int, scan_rc: int, bad_log: bool = False):
        (self.tmp / "云端交付" / "build_baseline.py").write_text(
            f"import sys\nprint('mock baseline rc={base_rc}')\nsys.exit({base_rc})\n",
            encoding="utf-8",
        )
        (self.tmp / "云端交付" / "epd_voice_scan.py").write_text(
            f"import sys\nprint('mock scan rc={scan_rc}')\nsys.exit({scan_rc})\n",
            encoding="utf-8",
        )
        data_dir = self.tmp / "data"
        log_dir = data_dir / "logs"
        log_file = log_dir / f"test_{base_rc}_{scan_rc}_{int(bad_log)}.log"
        if bad_log:
            # 将 LOG 路径建成目录，强制 tee -a "$LOG" 写入失败
            log_file.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["EPD_BASE"] = _to_posix(str(self.tmp))
        env["EPD_PY"] = _to_posix(sys.executable)
        env["EPD_LIT_DIR"] = _to_posix(str(self.tmp / "lit"))
        env["EPD_NEWS_DIR"] = _to_posix(str(self.tmp / "news"))
        env["EPD_DATA"] = _to_posix(str(data_dir))
        env["EPD_LOGDIR"] = _to_posix(str(log_dir))
        env["EPD_LOG"] = _to_posix(str(log_file))
        env["HOME"] = _to_posix(str(self.tmp))  # 避免读取宿主机真实 env

        proc = subprocess.run(
            [self.bash, _to_posix(str(self.SCRIPT))],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
        return proc.returncode, proc.stdout, proc.stderr, log_text

    def test_m1_lf_and_bash_syntax(self):
        raw = self.SCRIPT.read_bytes()
        self.assertNotIn(b"\r", raw, "run_weekly.sh 必须使用 Unix LF 换行")
        proc = subprocess.run([self.bash, "-n", _to_posix(str(self.SCRIPT))], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, f"bash -n 语法检查失败: {proc.stderr}")

    def test_m1_all_exit_code_scenarios(self):
        # 1. 都成功 -> 0, [OK]
        rc, _out, _err, log = self._run_script(0, 0)
        self.assertEqual(rc, 0)
        self.assertIn("[OK]", log)

        # 2. 仅基线失败，采集成功 -> 10, [ERROR]（绝不能判 OK）
        rc, _out, _err, log = self._run_script(1, 0)
        self.assertEqual(rc, 10)
        self.assertIn("[ERROR]", log)
        self.assertNotIn("结论: [OK]", log)

        # 3. 基线成功，采集致命失败 -> 11, [ERROR]
        rc, _out, _err, log = self._run_script(0, 1)
        self.assertEqual(rc, 11)
        self.assertIn("[ERROR]", log)

        # 4. 两段同时失败 -> 12, [ERROR]
        rc, _out, _err, log = self._run_script(1, 1)
        self.assertEqual(rc, 12)
        self.assertIn("[ERROR]", log)

        # 5. 低采量 -> 2, [WARN]
        rc, _out, _err, log = self._run_script(0, 2)
        self.assertEqual(rc, 2)
        self.assertIn("[WARN]", log)

        # 6. 无信号 -> 3, [INFO]
        rc, _out, _err, log = self._run_script(0, 3)
        self.assertEqual(rc, 3)
        self.assertIn("[INFO]", log)

        # 7. 日志写入失败 -> 13（非零）
        rc, _out, err, _log = self._run_script(0, 0, bad_log=True)
        self.assertEqual(rc, 13, f"日志写入失败应返回 13，实际 {rc}，stderr={err}")


class TestM2LienyLicense(unittest.TestCase):
    """M2: Lieny check_license 429/503/401 不落入 activate，保留 instance_id。"""

    def setUp(self):
        self.srv = _load_module(
            "lieny_server_test",
            WORKSPACE / "2026-11-23_独立开发出海AI产品操盘手册" / "40_林野" / "04_产品代码_林野v0.1" / "server.py",
        )

    def test_m2_validate_429_single_call_no_activate(self):
        calls = []
        def fake_post(path, payload, api_key):
            calls.append((path, payload))
            return 429, {"detail": "rate limited"}

        with mock.patch.object(self.srv, "read_creem_key", return_value="creem_test_key"), \
             mock.patch.object(self.srv, "creem_post", side_effect=fake_post):
            info, why = self.srv.check_license("KEY-12345678", "web-abc", instance_id="lki_existing_1")
        self.assertIsNone(info)
        self.assertEqual(why, self.srv.MSG_LIC_BUSY)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/v1/licenses/validate")
        self.assertEqual(calls[0][1]["instance_id"], "lki_existing_1")

    def test_m2_validate_503_single_call_no_activate(self):
        calls = []
        def fake_post(path, payload, api_key):
            calls.append((path, payload))
            return 503, {"detail": "service unavailable"}

        with mock.patch.object(self.srv, "read_creem_key", return_value="creem_test_key"), \
             mock.patch.object(self.srv, "creem_post", side_effect=fake_post):
            info, why = self.srv.check_license("KEY-12345678", "web-abc", instance_id="lki_existing_2")
        self.assertIsNone(info)
        self.assertEqual(why, self.srv.MSG_LIC_UPSTREAM)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "/v1/licenses/validate")

    def test_m2_validate_401_misconfigured_no_activate(self):
        calls = []
        def fake_post(path, payload, api_key):
            calls.append((path, payload))
            return 401, {"detail": "unauthorized"}

        with mock.patch.object(self.srv, "read_creem_key", return_value="creem_test_key"), \
             mock.patch.object(self.srv, "creem_post", side_effect=fake_post):
            info, why = self.srv.check_license("KEY-12345678", "web-abc", instance_id="lki_existing_3")
        self.assertIsNone(info)
        self.assertEqual(why, self.srv.MSG_LIC_MISCFG)
        self.assertEqual(len(calls), 1)

    def test_m2_validate_404_falls_back_to_activate(self):
        calls = []
        def fake_post(path, payload, api_key):
            calls.append((path, payload))
            if path.endswith("/validate"):
                return 404, {"detail": "not found"}
            return 200, {"status": "active", "product_id": "", "instance": {"id": "lki_new_9"}}

        with mock.patch.object(self.srv, "read_creem_key", return_value="creem_test_key"), \
             mock.patch.object(self.srv, "creem_post", side_effect=fake_post), \
             mock.patch.object(self.srv, "CREEM_PRODUCT_IDS", set()):
            info, why = self.srv.check_license("KEY-12345678", "web-abc", instance_id="lki_stale")
        self.assertEqual(why, "")
        self.assertEqual(info["instanceId"], "lki_new_9")
        self.assertEqual([c[0] for c in calls], ["/v1/licenses/validate", "/v1/licenses/activate"])

    def test_m2_activate_transient_errors_not_misreported_as_bad_key(self):
        with mock.patch.object(self.srv, "read_creem_key", return_value="creem_test_key"):
            with mock.patch.object(self.srv, "creem_post", return_value=(429, {})):
                info, why = self.srv.check_license("KEY-12345678", "web-abc", instance_id="")
                self.assertIsNone(info)
                self.assertEqual(why, self.srv.MSG_LIC_BUSY)
            with mock.patch.object(self.srv, "creem_post", return_value=(503, {})):
                info, why = self.srv.check_license("KEY-12345678", "web-abc", instance_id="")
                self.assertIsNone(info)
                self.assertEqual(why, self.srv.MSG_LIC_UPSTREAM)


class TestM3MicrocapsuleBatchExport(unittest.TestCase):
    """M3: batch.py export_batch_csv 四批标定导出与重复性表独立单位列。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_m3_batch_"))
        mc_dir = str(WORKSPACE / "microcapsule-analyzer")
        if mc_dir not in sys.path:
            sys.path.insert(0, mc_dir)
        # export_batch_csv / repeatability 仅依赖标准库与 numpy；在无 cv2 的基础 Python 环境中做轻量模块替身
        self._stubbed_mods = []
        for dep in ("cv2",):
            if dep not in sys.modules:
                try:
                    __import__(dep)
                except ImportError:
                    sys.modules[dep] = mock.MagicMock()
                    self._stubbed_mods.append(dep)
        import batch as mc_batch
        self.batch = mc_batch

    def tearDown(self):
        for dep in getattr(self, "_stubbed_mods", []):
            sys.modules.pop(dep, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _item(self, name: str, d50_px: float, scale: float | None):
        return self.batch.BatchItem(
            path=f"C:/fake/{name}",
            status=self.batch.STATUS_SUCCESS,
            reason="" if scale is not None else "未标定，按 px 出数",
            n_particles=120,
            d50_px=d50_px,
            d50_um=(d50_px * scale) if scale is not None else None,
            stats={"d50": d50_px, "d10": d50_px * 0.8, "d90": d50_px * 1.2, "vd50": d50_px * 1.05, "span": 0.4, "n": 120},
            scale_um_per_px=scale,
            scale_source="逐图" if scale is not None else "未标定",
        )

    def _export_rows(self, items, global_scale):
        res = self.batch.BatchResult(
            items=items,
            method_label="test",
            scale_um_per_px=global_scale,
            scale_uncertainty=0.02,
        )
        csv_path = self.batch.export_batch_csv(res, str(self.tmp), prefix="t")
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f))

    def test_m3_four_calibration_batches_and_repeatability_units(self):
        # 1. 仅逐图标定（无全局比例尺）
        rows1 = self._export_rows([self._item("a.png", 20.0, 0.5), self._item("b.png", 22.0, 0.5)], None)
        header1 = rows1[2]
        self.assertIn("D50_px", header1)
        self.assertIn("D50_μm", header1)
        idx_px, idx_um = header1.index("D50_px"), header1.index("D50_μm")
        self.assertEqual(rows1[3][idx_px], "20.00")
        self.assertEqual(rows1[3][idx_um], "10.00")
        # 重复性表必须带独立「单位」列，且 Span=无量纲，颗粒数=个，直径=μm
        rep_hdr_idx = next(i for i, r in enumerate(rows1) if r and r[0] == "指标")
        self.assertEqual(rows1[rep_hdr_idx], ["指标", "单位", "均值", "标准差", "CV%", "判定"])
        rep_map = {r[0]: r[1] for r in rows1[rep_hdr_idx + 1:] if len(r) >= 2}
        self.assertEqual(rep_map["Span"], "无量纲")
        self.assertTrue(any(v == "个" for k, v in rep_map.items() if "颗粒" in k or "Particle" in k or k == "颗粒数"))
        self.assertTrue(any(v == "μm" for k, v in rep_map.items() if "D50" in k))

        # 2. 混合标定（1张标定 + 1张未标定）
        rows2 = self._export_rows([self._item("c1.png", 20.0, 0.5), self._item("c2.png", 25.0, None)], None)
        self.assertEqual(rows2[3][idx_um], "10.00")
        self.assertEqual(rows2[4][idx_um], "")
        rep_hdr_idx2 = next(i for i, r in enumerate(rows2) if r and r[0] == "指标")
        rep_map2 = {r[0]: r[1] for r in rows2[rep_hdr_idx2 + 1:] if len(r) >= 2}
        self.assertEqual(rep_map2["Span"], "无量纲")
        self.assertTrue(any(v == "px" for k, v in rep_map2.items() if "D50" in k))

        # 3. 全局标定
        rows3 = self._export_rows([self._item("g1.png", 20.0, 0.5), self._item("g2.png", 24.0, 0.5)], 0.5)
        self.assertEqual(rows3[3][idx_px], "20.00")
        self.assertEqual(rows3[3][idx_um], "10.00")

        # 4. 全未标定（仍保留 D50_μm 列但留空）
        rows4 = self._export_rows([self._item("u1.png", 20.0, None), self._item("u2.png", 24.0, None)], None)
        self.assertIn("D50_μm", rows4[2])
        self.assertEqual(rows4[3][idx_um], "")
        self.assertEqual(rows4[4][idx_um], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
