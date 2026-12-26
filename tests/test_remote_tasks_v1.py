#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
云端自然语言远程派单闭环（v1.9.0 · 方案 A）全链路单测：
  1. 本机调度器 _dispatch/remote_task_worker.py：安全红线、公式自动路由、方案 A 高风险停批门禁、批准后执行、取消与验收。
  2. 云端工作台 workbench/server.py：/api/remote-tasks/submit、/api/remote-tasks、/api/remote-tasks/action、/api/state 集成。
"""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

PROJ_ROOT = Path(__file__).resolve().parent.parent
WS_ROOT = PROJ_ROOT.parent
WORKER_PATH = WS_ROOT / '_dispatch' / 'remote_task_worker.py'
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

from workbench import server as wb_server  # noqa: E402


def _load_worker():
    spec = importlib.util.spec_from_file_location('remote_task_worker_mod', str(WORKER_PATH))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class TestRemoteTaskWorkerPolicyA(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.rt_dir = self.root / 'remote_tasks'
        self.inbox = self.rt_dir / 'inbox'
        self.actions = self.rt_dir / 'actions'
        self.results = self.rt_dir / 'results'
        self.reports = self.root / '01_可行性报告'
        self.locks = self.root / 'locks'
        self.worker = _load_worker()

        self._patches = [
            mock.patch.object(self.worker, 'REMOTE_TASKS_DIR', self.rt_dir),
            mock.patch.object(self.worker, 'INBOX_DIR', self.inbox),
            mock.patch.object(self.worker, 'ACTIONS_DIR', self.actions),
            mock.patch.object(self.worker, 'RESULTS_DIR', self.results),
            mock.patch.object(self.worker, 'ARCHIVED_INBOX_DIR', self.inbox / '_archived'),
            mock.patch.object(self.worker, 'ARCHIVED_ACTIONS_DIR', self.actions / '_archived'),
            mock.patch.object(self.worker, 'REPORTS_DIR', self.reports),
            mock.patch.object(self.worker, 'LOCKS_DIR', self.locks),
            mock.patch.object(self.worker, 'LOCK_FILE', self.locks / 'remote_task_worker.lock'),
            mock.patch.object(self.worker, 'LOG_FILE', self.root / 'worker.log'),
            mock.patch.object(self.worker, 'STOP_FILE', self.root / 'STOP'),
        ]
        for p in self._patches:
            p.start()
        self.worker.ensure_dirs()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    def _enqueue(self, tid, prompt, project_hint='', policy='A'):
        fp = self.inbox / f'{tid}.json'
        fp.write_text(json.dumps({
            'task_id': tid,
            'prompt': prompt,
            'project_hint': project_hint,
            'policy': policy,
            'created_at': '2026-12-22T14:00:00+08:00',
        }, ensure_ascii=False), encoding='utf-8')
        return fp

    def _enqueue_action(self, tid, action, note=''):
        fp = self.actions / f'ACT-{tid}-20261222-140500-abcd.json'
        fp.write_text(json.dumps({
            'action_id': fp.stem,
            'task_id': tid,
            'action': action,
            'note': note,
            'created_at': '2026-12-22T14:05:00+08:00',
        }, ensure_ascii=False), encoding='utf-8')
        return fp

    def test_forbidden_prompt_blocked(self):
        self._enqueue('RT-20261222-140000-0001', '去检查一下 isolated-peer 的配置并 git push 上去')
        with mock.patch.object(self.worker, '_execute_coding_task') as m_exec:
            done = self.worker.process_pending_queue(use_llm=False, dry_run=True)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]['status'], 'BLOCKED')
        m_exec.assert_not_called()

    def test_policy_a_high_risk_halts_then_runs_after_approval(self):
        tid = 'RT-20261222-140000-0002'
        self._enqueue(tid, '重构核心架构并调整登录鉴权与数据库表结构', project_hint='career_intel_agent', policy='A')
        with mock.patch.object(self.worker, '_execute_coding_task') as m_exec:
            done1 = self.worker.process_pending_queue(use_llm=False, dry_run=False)
        self.assertEqual(len(done1), 1)
        self.assertEqual(done1[0]['status'], 'PLAN_PENDING_APPROVAL')
        self.assertEqual(done1[0]['plan']['risk_level'], 'high')
        m_exec.assert_not_called()

        # 用户在手机上点「批准开工」
        self._enqueue_action(tid, 'APPROVE_PLAN', '同意在独立 Worktree 重构')
        fake_res = {
            'executor': 'codex_cli',
            'model': 'gpt-6.3-astra',
            'branch': f'codex/{tid}',
            'exit_code': 0,
            'duration_sec': 12.3,
            'changed_files': ['app.py', 'tests/test_app.py'],
            'verify_passed': True,
            'output_summary': '已完成重构并通过单测',
            'report_path': '',
        }
        with mock.patch.object(self.worker, '_execute_coding_task', return_value=fake_res) as m_exec2:
            done2 = self.worker.process_pending_queue(use_llm=False, dry_run=False)
        self.assertEqual(len(done2), 1)
        self.assertEqual(done2[0]['status'], 'WAIT_USER_ACCEPTANCE')
        self.assertEqual(done2[0]['execution']['branch'], f'codex/{tid}')
        m_exec2.assert_called_once()

        # 用户点击确认验收
        self._enqueue_action(tid, 'ACCEPT', '验收通过')
        done3 = self.worker.process_pending_queue(use_llm=False, dry_run=False)
        self.assertEqual(len(done3), 1)
        self.assertEqual(done3[0]['status'], 'ACCEPTED')

    def test_p0_lieny_always_treated_as_high_risk(self):
        tid = 'RT-20261222-140000-0003'
        self._enqueue(tid, '给 Lieny Studio 首页改一下按钮文案', project_hint='lieny_studio', policy='A')
        done = self.worker.process_pending_queue(use_llm=False, dry_run=True)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]['status'], 'PLAN_PENDING_APPROVAL')
        self.assertEqual(done[0]['plan']['risk_level'], 'high')

    def test_batch_routes_to_deepseek_and_auto_runs(self):
        tid = 'RT-20261222-140000-0004'
        self._enqueue(tid, '批量检查全部文件并补齐缺失注释', project_hint='career_intel_agent', policy='A')
        fake_res = {
            'executor': 'deepseek_dev_agent',
            'model': 'deepseek-chat',
            'branch': f'dev/{tid}',
            'exit_code': 0,
            'duration_sec': 4.2,
            'changed_files': ['a.py'],
            'verify_passed': True,
            'output_summary': '批量处理完成',
            'report_path': '',
        }
        with mock.patch.object(self.worker, '_execute_coding_task', return_value=fake_res) as m_exec:
            done = self.worker.process_pending_queue(use_llm=False, dry_run=False)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]['status'], 'WAIT_USER_ACCEPTANCE')
        self.assertEqual(done[0]['plan']['assessment']['mode'], 'DEEPSEEK_BATCH')
        m_exec.assert_called_once()

    def test_research_routes_readonly_and_writes_report(self):
        tid = 'RT-20261222-140000-0005'
        self._enqueue(tid, '调研对比 2026 年主流 Three.js 场景优化方案并给选型报告', project_hint='academy_city_3d', policy='A')
        done = self.worker.process_pending_queue(use_llm=False, dry_run=True)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]['status'], 'WAIT_USER_ACCEPTANCE')
        self.assertEqual(done[0]['plan']['task_type'], 'research')
        self.assertEqual(done[0]['plan']['assessment']['mode'], 'RESEARCH_ONLINE')
        self.assertEqual(done[0]['execution']['executor'], 'wb_a_online_search')
        self.assertTrue(done[0]['execution'].get('online_search'))

    def test_cancel_action_updates_status(self):
        tid = 'RT-20261222-140000-0006'
        self._enqueue(tid, '重构整个系统核心架构', project_hint='career_intel_agent', policy='A')
        self.worker.process_pending_queue(use_llm=False, dry_run=True)
        self._enqueue_action(tid, 'CANCEL', '暂不需要')
        done = self.worker.process_pending_queue(use_llm=False, dry_run=True)
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]['status'], 'CANCELLED')

    def test_windows_subprocess_hides_console_window(self):
        # 源码中除 _run_hidden 定义本身外，严禁出现裸 subprocess.run( 避免 pythonw 下每 3 分钟闪黑框
        src = WORKER_PATH.read_text(encoding='utf-8')
        self.assertEqual(src.count('subprocess.run('), 1)
        if os.name == 'nt':
            with mock.patch.object(self.worker.subprocess, 'run') as m_run:
                self.worker._run_hidden(['ssh', '-V'], capture_output=True)
            _, kw = m_run.call_args
            self.assertTrue(kw.get('creationflags', 0) & getattr(self.worker.subprocess, 'CREATE_NO_WINDOW', 0x08000000))
            si = kw.get('startupinfo')
            self.assertIsNotNone(si)
            self.assertEqual(si.wShowWindow, 0)


class TestWorkbenchRemoteTasksAPI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / '_dispatch').mkdir(parents=True, exist_ok=True)
        (self.root / 'KnowledgeBase').mkdir(parents=True, exist_ok=True)
        (self.root / '_dispatch' / 'dispatch_board.json').write_text(json.dumps({
            'max_active_dev': 1,
            'global_stop': False,
            'projects': [
                {'project_id': 'career_intel_agent', 'name': '行业情报与职业规划智能体', 'priority': 'P1', 'status': 'WAIT_USER_ACCEPTANCE'},
            ],
        }, ensure_ascii=False), encoding='utf-8')
        (self.root / 'KnowledgeBase' / 'kb_catalog.json').write_text(json.dumps({'documents': []}), encoding='utf-8')

        self.token = 'test_token_remote_tasks_123456'
        self._orig_token = wb_server.AUTH_TOKEN
        wb_server.AUTH_TOKEN = self.token
        self.srv = wb_server.create_server('127.0.0.1', 0, str(self.root))
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        wb_server.AUTH_TOKEN = self._orig_token
        self.tmp.cleanup()

    def _req(self, path, method='GET', body=None):
        url = f'http://127.0.0.1:{self.port}{path}'
        data = json.dumps(body).encode('utf-8') if body is not None else None
        headers = {'Authorization': f'Bearer {self.token}'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode('utf-8'))

    def test_health_version_and_remote_task_lifecycle(self):
        code, h = self._req('/api/health')
        self.assertEqual(code, 200)
        self.assertEqual(h['version'], wb_server.VERSION)

        # 1. 红线拦截
        code_bad, body_bad = self._req('/api/remote-tasks/submit', 'POST', {'prompt': '帮我改一下 isolated-peer 的配置'})
        self.assertEqual(code_bad, 400)
        self.assertIn('红线', body_bad['error'])

        # 2. 正常提交
        code_ok, body_ok = self._req('/api/remote-tasks/submit', 'POST', {
            'prompt': '给行业情报智能体加一个复制按钮并补单测',
            'project_hint': 'career_intel_agent',
            'policy': 'A',
        })
        self.assertEqual(code_ok, 200)
        tid = body_ok['task']['task_id']
        self.assertTrue(tid.startswith('RT-'))

        # 3. /api/state 与 /api/remote-tasks 立即可见
        code_st, st = self._req('/api/state')
        self.assertEqual(code_st, 200)
        items = st['remote_tasks']['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['task_id'], tid)
        self.assertEqual(items[0]['status'], 'QUEUED')

        # 4. 模拟本机写回 PLAN_PENDING_APPROVAL 结果
        res_dir = self.root / '_dispatch' / 'remote_tasks' / 'results'
        res_dir.mkdir(parents=True, exist_ok=True)
        (res_dir / f'{tid}.json').write_text(json.dumps({
            'task_id': tid,
            'prompt': '重构核心认证',
            'status': 'PLAN_PENDING_APPROVAL',
            'plan': {'risk_level': 'high', 'assessment': {'mode': 'CODEX_SOLO', 'model': 'gpt-6.3-astra', 'effort': 'high'}},
            'execution': {'output_summary': '等待批准'},
            'updated_at': '2026-12-22T14:10:00+08:00',
        }, ensure_ascii=False), encoding='utf-8')

        # 5. 提交 APPROVE_PLAN 动作后立刻叠加 pending_action
        code_act, body_act = self._req('/api/remote-tasks/action', 'POST', {
            'task_id': tid,
            'action': 'APPROVE_PLAN',
            'note': '批准开工',
        })
        self.assertEqual(code_act, 200)
        rt_item = body_act['remote_tasks']['items'][0]
        self.assertEqual(rt_item['pending_action']['action'], 'APPROVE_PLAN')

        # 6. 一键粘贴链接入库（0.1s 确定性直写 inbox_events/agent-primary，免调云端秘书）
        code_in_bad, _ = self._req('/api/inbox/submit', 'POST', {'url': '这里根本没有网址'})
        self.assertEqual(code_in_bad, 400)

        code_in_ok, body_in = self._req('/api/inbox/submit', 'POST', {
            'url': '【测试标题】 https://b23.tv/xO0igTL 值得看',
            'note': 'AI安全',
        })
        self.assertEqual(code_in_ok, 200)
        ev = body_in['event']
        self.assertEqual(ev['platform'], 'bilibili')
        self.assertEqual(ev['url'], 'https://b23.tv/xO0igTL')
        self.assertIn('AI安全', ev['note'])
        written_fp = self.root / '_dispatch' / 'inbox_events' / 'agent-primary' / ev['file']
        self.assertTrue(written_fp.is_file())


class TestDataXResearchFetch(unittest.TestCase):
    def test_budget_clamp_auto_platforms_and_mock_fetch(self):
        from tools import datax_research_fetch as dx

        # 预算硬上限封顶 $0.15
        self.assertEqual(dx.clamp_budget(99.0), dx.HARD_BUDGET_CEILING)
        self.assertEqual(dx.choose_platforms('知乎知学堂 大模型', 'auto'), ['zhihu', 'reddit', 'youtube'])
        self.assertEqual(dx.choose_platforms('AI agent workflow', 'auto'), ['reddit', 'youtube', 'tiktok'])

        calls = []

        def fake_http(url, params, headers, timeout):
            calls.append((url, params, headers))
            self.assertEqual(headers.get('X-Max-Price'), '0.01')
            if '/zhihu/' in url:
                return {
                    'meta': {'billing': {'amount': '0.004', 'balance_after': '3.1200'}},
                    'data': {'items': [{'id': '12345', 'title': '知乎实测评价', 'excerpt': '真实回答摘录', 'author': {'name': '匿名用户'}}]},
                }
            if '/reddit/posts/search' in url:
                return {
                    'meta': {'billing': {'amount': '0.004', 'balance_after': '3.1160'}},
                    'data': {'items': [{'id': 'abc123', 'title': 'Reddit review', 'selftext': 'Body text', 'url': '/r/SaaS/comments/abc123/test'}]},
                }
            if '/reddit/posts/comments/list' in url:
                return {
                    'meta': {'billing': {'amount': '0.004', 'balance_after': '3.1120'}},
                    'data': {'items': [{'id': 'c1', 'text': 'First real comment'}]},
                }
            return {'meta': {'billing': {'amount': '0.004'}}, 'data': {'items': []}}

        # 预算设为 0.018 -> 允许 1 次调用后继续第 2 次（spent=0.004 + 0.01 <= 0.018），第 3 次（0.008 + 0.01 <= 0.018），第 4 次熔断拦截！
        res = dx.fetch_evidence(
            '知乎知学堂',
            platforms=['zhihu', 'reddit', 'youtube'],
            budget=0.018,
            with_comments=True,
            api_key='dx_test_key_only',
            http_get=fake_http,
        )
        self.assertTrue(res['ok'])
        self.assertEqual(res['calls'], 3)
        self.assertAlmostEqual(res['spent_usd'], 0.012, places=4)
        self.assertEqual(res['balance_after_usd'], 3.112)
        self.assertTrue(any('预算上限拦截' in e for e in res['errors']))
        md = dx.render_markdown(res)
        self.assertIn('知乎实测评价', md)
        self.assertIn('First real comment', md)
        self.assertNotIn('dx_test_key_only', md)


class TestCodebuddyJsonParser(unittest.TestCase):
    def test_truncated_raw_trace_never_leaks_json(self):
        from workbench import server as wb_server

        truncated = (
            '[{"type":"tool_result","status":"completed","output":{"type":"text","text":"Stdout: {\\"kind\\":\\"PROJECT_DECISION\\"}"},'
            '"providerData":{"conversationRequestId":"abc"},"sessionId":"01a27547-9cd1-718c-9246-862d3ba47ce1","cwd":"/root/pr'
        )
        reply, sid = wb_server._parse_codebuddy_json(truncated)
        self.assertEqual(sid, '01a27547-9cd1-718c-9246-862d3ba47ce1')
        self.assertIn('已拦截原始 JSON 日志', reply)
        self.assertNotIn('providerData', reply)
        self.assertNotIn('PROJECT_DECISION', reply)

    def test_noisy_ndjson_extracts_result_cleanly(self):
        from workbench import server as wb_server

        noisy = (
            'Warning: experimental flag\n'
            '{"type":"assistant","sessionId":"sid_12345678","message":{"content":[{"type":"text","text":"中间思考"}]}}\n'
            '{"type":"result","session_id":"sid_12345678","result":"最终干净结论"}\n'
        )
        reply, sid = wb_server._parse_codebuddy_json(noisy)
        self.assertEqual(sid, 'sid_12345678')
        self.assertEqual(reply, '最终干净结论')


class TestKbMediaAssets(unittest.TestCase):
    def test_kb_doc_rewrites_assets_and_asset_endpoint_serves_webp(self):
        import threading
        import urllib.error
        import urllib.parse
        import urllib.request
        from workbench import server as wb_server

        with tempfile.TemporaryDirectory() as td:
            formal_dir = os.path.join(td, 'KnowledgeBase', '00_正式库')
            cat_dir = os.path.join(formal_dir, '02_AI·Agent与VibeCoding')
            asset_dir = os.path.join(formal_dir, 'assets', 'KB-02-060')
            os.makedirs(cat_dir, exist_ok=True)
            os.makedirs(asset_dir, exist_ok=True)

            md_path = os.path.join(cat_dir, 'sample.md')
            with open(md_path, 'w', encoding='utf-8') as f:
                f.write('# 示例\n\n![关键帧 00:06](../assets/KB-02-060/frame_00m06s.webp)\n')
            with open(os.path.join(td, 'KnowledgeBase', 'kb_catalog.json'), 'w', encoding='utf-8') as f:
                json.dump({
                    'documents': [
                        {
                            'kb_id': 'KB-02-060',
                            'title': '示例视频',
                            'category': '02_AI·Agent与VibeCoding',
                            'md_rel_path': '00_正式库/02_AI·Agent与VibeCoding/sample.md',
                        }
                    ]
                }, f, ensure_ascii=False)

            fake_webp = b'RIFF\x10\x00\x00\x00WEBPVP8 \x04\x00\x00\x00\x00\x00\x00\x00'
            with open(os.path.join(asset_dir, 'frame_00m06s.webp'), 'wb') as f:
                f.write(fake_webp)

            doc, err = wb_server.read_kb_document(td, 'KB-02-060')
            self.assertIsNone(err)
            self.assertIn('![关键帧 00:06](api/kb/asset?path=assets/KB-02-060/frame_00m06s.webp)', doc['markdown'])

            orig_token = wb_server.AUTH_TOKEN
            wb_server.AUTH_TOKEN = 'test_media_tok'
            srv = wb_server.create_server(host='127.0.0.1', port=0, data_root=td)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f'http://127.0.0.1:{port}/api/kb/asset?path=assets/KB-02-060/frame_00m06s.webp',
                    headers={'Authorization': 'Bearer test_media_tok'},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get('Content-Type'), 'image/webp')
                    self.assertEqual(resp.read(), fake_webp)

                for bad_path in [
                    'assets/KB-02-060/../../secret.txt',
                    'assets/KB-02-060/manifest.json',
                    '_media_local/KB-02-060/clip.mp4',
                ]:
                    bad_req = urllib.request.Request(
                        f'http://127.0.0.1:{port}/api/kb/asset?path={urllib.parse.quote(bad_path)}',
                        headers={'Authorization': 'Bearer test_media_tok'},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(bad_req, timeout=5)
                    self.assertEqual(ctx.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()
                wb_server.AUTH_TOKEN = orig_token


if __name__ == '__main__':
    unittest.main()
