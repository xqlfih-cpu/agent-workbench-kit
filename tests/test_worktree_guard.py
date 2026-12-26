"""Integration tests for runtime locks, worktrees and accounting."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from runtime import worktree_guard as guard


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-m", "runtime.worktree_guard"]


class WorktreeGuardTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT / "tests")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.locks = self.directory / "锁.json"

    def acquire(self, ticket, scope=None, **options):
        return guard.acquire_lock(self.locks, "项目", "agent", ticket, scope, **options)

    def test_conflicts_capacity_and_release(self):
        first = self.acquire("A", ["src"])
        self.assertTrue(first["ok"])
        for path in ("src", "src/sub", "."):
            with self.subTest(path=path):
                conflict = self.acquire("B", [path])
                self.assertEqual(conflict["reason"], "PATH_CONFLICT")
                self.assertEqual(conflict["conflict_lock"], first["lock"])
        self.assertTrue(self.acquire("B", ["src-other"])["ok"])
        capped = self.acquire("C", ["docs"])
        self.assertEqual(capped, {
            "ok": False, "reason": "PARALLEL_CAP_REACHED", "active_count": 2, "max_parallel": 2,
        })
        self.assertTrue(guard.release_lock(self.locks, first["lock"]["lock_id"])["ok"])
        self.assertTrue(self.acquire("C", ["src"])["ok"])

    def test_recognizes_distinct_worktrees_and_shared_worktree(self):
        tree = self.directory / "隔离"
        self.assertTrue(self.acquire("A", worktree_path=tree)["ok"])
        other = self.acquire("B", ["src"], worktree_path=tree)
        self.assertEqual(other["reason"], "PATH_CONFLICT")
        self.assertTrue(self.acquire("B", ["src"], worktree_path=tree.with_name("other"))["ok"])

    def test_heartbeat_reap_and_automatic_expiry(self):
        with patch.object(guard.time, "time", return_value=100) as clock:
            one = self.acquire("A", ttl_sec=10)["lock"]["lock_id"]
            clock.return_value = 105
            self.assertEqual(guard.heartbeat_lock(self.locks, one)["lock"]["heartbeat_ts"], 105)
            clock.return_value = 115
            self.assertEqual(guard.reap_stale_locks(self.locks)["reaped_count"], 0)
            clock.return_value = 116
            self.assertEqual(guard.heartbeat_lock(self.locks, one)["reason"], "LOCK_NOT_FOUND")
            self.assertEqual(guard.reap_stale_locks(self.locks)["reaped_locks"][0]["lock_id"], one)
            self.assertTrue(self.acquire("B", ttl_sec=1)["ok"])
            clock.return_value = 118
            self.assertTrue(self.acquire("C")["ok"])
            self.assertEqual([lock["ticket_id"] for lock in guard.list_locks(self.locks)], ["C"])

    def run_cli(self, *args, **kwargs):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        return subprocess.run(
            [*CLI, *args], capture_output=True, cwd=ROOT, encoding="utf-8", env=env, **kwargs,
        )

    def test_simultaneous_cli_clients_cannot_overbook(self):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        processes = [
            subprocess.Popen(
                [*CLI, "lock-acquire", "--locks-file", str(self.locks), "--project", "项目",
                 "--owner-agent", "agent", "--ticket-id", str(index), "--scope-path", str(index), "--json"],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", env=env,
            )
            for index in range(6)
        ]
        try:
            results = [json.loads(process.communicate(timeout=20)[0]) for process in processes]
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate()
        self.assertEqual(sum(result["ok"] for result in results), 2)
        self.assertEqual(
            [result["reason"] for result in results if not result["ok"]],
            ["PARALLEL_CAP_REACHED"] * 4,
        )
        self.assertEqual(len(guard.list_locks(self.locks)), 2)

    def test_worktree_isolation_and_cleanup(self):
        repo = self.directory / "主仓"
        repo.mkdir()

        def git(*args, check=True):
            return subprocess.run(
                ["git", "-C", str(repo), *args], check=check, capture_output=True,
                encoding="utf-8", errors="replace",
            )

        git("init")
        tracked = repo / "代码.txt"
        tracked.write_text("baseline", encoding="utf-8")
        git("add", "--", tracked.name)
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "baseline")
        baseline = git("rev-parse", "HEAD").stdout.strip()
        created = guard.create_worktree(repo, "T-SYN03-01")
        self.assertTrue(created["ok"], created)
        self.assertEqual(created["base_commit"], baseline)
        self.assertEqual(created["branch"], "agent/T-SYN03-01")
        tree = Path(created["worktree_path"])
        self.assertEqual(tree, self.directory / ".agent_worktrees" / repo.name / "T-SYN03-01")
        self.assertEqual(guard.create_worktree(repo, "T-SYN03-01")["reason"], "BRANCH_EXISTS")
        self.assertFalse(guard.inspect_worktree(tree)["dirty"])
        (tree / tracked.name).write_text("modified", encoding="utf-8")
        (tree / "新文件.txt").write_text("new", encoding="utf-8")
        self.assertEqual(tracked.read_text(encoding="utf-8"), "baseline")
        self.assertEqual(git("status", "--porcelain").stdout, "")
        refused = guard.cleanup_worktree(repo, tree)
        self.assertEqual(refused["reason"], "WORKTREE_DIRTY")
        self.assertCountEqual(refused["changed_files"], [tracked.name, "新文件.txt"])
        self.assertTrue(tree.exists())
        self.assertEqual(guard.cleanup_worktree(repo, repo, force=True)["reason"], "NOT_LINKED_WORKTREE")
        cleaned = guard.cleanup_worktree(repo, tree, force=True, delete_branch=True)
        self.assertTrue(cleaned["ok"], cleaned)
        self.assertFalse(tree.exists())
        self.assertEqual(git("worktree", "list", "--porcelain").stdout.count("worktree "), 1)
        self.assertNotEqual(
            git("show-ref", "--verify", "refs/heads/agent/T-SYN03-01", check=False).returncode, 0,
        )

    def test_ledger_lights_and_grouped_runs(self):
        telemetry = self.directory / "agent_telemetry.json"
        telemetry.write_text(json.dumps({"runs": [
            {"project_id": "p", "agent_id": "a", "model": "m", "elapsed_sec": 15,
             "est_cost_cny": 0.5, "status": "DONE", "finished_at": "2026-12-14T02:00:00"},
            {"project": "p", "agent_key": "a", "model": "m", "elapsed_sec": 10,
             "cost_cny": 0.25, "status": "FAILED", "finished_at": "2026-12-14T01:00:00"},
            {"project": "p", "agent_key": "a", "model": "n"},
            {"project": "q", "agent_key": "a", "model": "m"},
        ]}), encoding="utf-8")
        with patch.object(guard.time, "time", return_value=100) as clock:
            yellow = self.acquire("A", ["a"])
            clock.return_value = 800
            self.assertTrue(self.acquire("B", ["b"])["ok"])
            ledger = guard.build_runtime_ledger(self.locks, telemetry)
            self.assertEqual([row["light"] for row in ledger["workers"]], ["YELLOW", "GREEN"])
            clock.return_value = 1750
            self.assertEqual(guard.build_runtime_ledger(self.locks, telemetry)["workers"][0]["light"], "RED")
            self.assertTrue(guard.release_lock(self.locks, yellow["lock"]["lock_id"])["ok"])
        self.assertEqual(ledger["parallel_slots"], {"used": 2, "max": 2, "available": 0, "status": "FULL"})
        self.assertEqual(ledger["summary"], {
            "active_workers": 2, "idle_warnings": 1, "total_tracked_runs": 4, "total_est_cost_cny": 0.75,
        })
        rows = ledger["ledger_by_project"]
        self.assertEqual([(row["project"], row["model"]) for row in rows], [("p", "m"), ("p", "n"), ("q", "m")])
        self.assertEqual(rows[0], {
            "project": "p", "agent_key": "a", "model": "m", "runs": 2,
            "total_elapsed_sec": 25.0, "est_cost_cny": 0.75,
            "last_status": "DONE", "last_run_at": "2026-12-14T02:00:00",
        })

    def test_json_cli(self):
        self.assertTrue(self.acquire("A")["ok"])
        listed = self.run_cli("--locks-file", str(self.locks), "lock-list", "--json", check=True)
        self.assertEqual(json.loads(listed.stdout)[0]["project"], "项目")
        ledger = self.run_cli(
            "ledger", "--locks-file", str(self.locks), "--telemetry-path",
            str(self.directory / "absent.json"), "--json", check=True,
        )
        self.assertEqual(json.loads(ledger.stdout)["summary"]["active_workers"], 1)


if __name__ == "__main__":
    unittest.main()
