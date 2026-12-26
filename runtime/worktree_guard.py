"""Task locks, Git worktree lifecycle, and an agent runtime ledger."""

import argparse
from contextlib import contextmanager
import json
import math
import ntpath
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


DEFAULT_MAX_PARALLEL = 2
DEFAULT_TTL_SEC = 1800
DEFAULT_LOCKS_FILE = Path(__file__).with_name("worktree_locks.json")
DEFAULT_TELEMETRY_PATH = Path(__file__).resolve().parents[1] / "_dispatch" / "agent_telemetry.json"


def _load_json(path, default):
    try:
        with Path(path).open(encoding="utf-8-sig") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return default


def _write_json(path, data):
    # Close the temporary file before replacing the target on Windows.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink()
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _lock_table(locks_file):
    path = Path(locks_file).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock a stable sidecar inode, since replacing the JSON changes its inode.
    with path.with_name(path.name + ".mutex").open("a+b") as mutex:
        if os.name == "nt":
            import msvcrt

            mutex.seek(0)
            msvcrt.locking(mutex.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(mutex.fileno(), fcntl.LOCK_EX)
        locks = _load_json(path, [])
        if not isinstance(locks, list):
            raise ValueError("锁表必须是 JSON 数组")
        original = locks.copy()
        yield locks
        if locks != original:
            _write_json(path, locks)


def _active(lock, now):
    return now - lock["heartbeat_ts"] <= lock.get("ttl_sec", DEFAULT_TTL_SEC)


def _scope(path):
    path = os.fspath(path).replace("\\", "/")
    if ntpath.splitdrive(path)[0] or path.startswith("/"):
        raise ValueError("scope_paths 必须是项目相对路径")
    normalized = posixpath.normpath(path)
    if normalized == ".." or normalized.startswith("../"):
        raise ValueError("scope_paths 不得超出项目目录")
    return os.path.normcase(normalized).replace("\\", "/")


def _overlap(left, right):
    return (
        left == "." or right == "." or left == right
        or left.startswith(right + "/") or right.startswith(left + "/")
    )


def _path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def acquire_lock(
    locks_file, project, owner_agent, ticket_id, scope_paths=None,
    worktree_path="", max_parallel=DEFAULT_MAX_PARALLEL, ttl_sec=DEFAULT_TTL_SEC,
):
    """Claim one development slot for a set of project-relative paths."""
    if max_parallel < 1 or ttl_sec <= 0 or not math.isfinite(ttl_sec):
        raise ValueError("max_parallel 和 ttl_sec 必须为正数")
    scopes = sorted({_scope(path) for path in scope_paths or ["."]})
    worktree = _path_key(worktree_path) if worktree_path else ""
    with _lock_table(locks_file) as locks:
        now = time.time()
        locks[:] = [lock for lock in locks if _active(lock, now)]
        if len(locks) >= max_parallel:
            return {
                "ok": False, "reason": "PARALLEL_CAP_REACHED",
                "active_count": len(locks), "max_parallel": max_parallel,
            }
        for lock in locks:
            other_tree = _path_key(lock["worktree_path"]) if lock.get("worktree_path") else ""
            if lock["project"] != project or worktree != other_tree:
                continue
            if any(_overlap(a, b) for a in scopes for b in lock["scope_paths"]):
                return {
                    "ok": False, "reason": "PATH_CONFLICT", "conflict_lock": lock,
                    "suggestion": "切换无冲突任务或启用 --worktree 独立副本",
                }
        lock = {
            "lock_id": uuid4().hex, "project": project, "owner_agent": owner_agent,
            "ticket_id": ticket_id, "scope_paths": scopes, "worktree_path": worktree,
            "created_ts": now, "heartbeat_ts": now, "ttl_sec": ttl_sec,
        }
        locks.append(lock)
        return {"ok": True, "lock": lock}


def heartbeat_lock(locks_file, lock_id):
    with _lock_table(locks_file) as locks:
        now = time.time()
        for index, lock in enumerate(locks):
            if lock["lock_id"] == lock_id and _active(lock, now):
                locks[index] = {**lock, "heartbeat_ts": now}
                return {"ok": True, "lock": locks[index]}
    return {"ok": False, "reason": "LOCK_NOT_FOUND"}


def release_lock(locks_file, lock_id):
    with _lock_table(locks_file) as locks:
        for index, lock in enumerate(locks):
            if lock["lock_id"] == lock_id:
                locks.pop(index)
                return {"ok": True, "lock": lock}
    return {"ok": False, "reason": "LOCK_NOT_FOUND"}


def reap_stale_locks(locks_file):
    with _lock_table(locks_file) as locks:
        now = time.time()
        stale = [lock for lock in locks if not _active(lock, now)]
        locks[:] = [lock for lock in locks if _active(lock, now)]
    return {"ok": True, "reaped_count": len(stale), "reaped_locks": stale}


def list_locks(locks_file):
    with _lock_table(locks_file) as locks:
        now = time.time()
        return [lock for lock in locks if _active(lock, now)]


def _git(directory, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(directory), *args], check=check, capture_output=True,
        encoding="utf-8", errors="replace",
    )


def _git_error(error):
    return {"ok": False, "reason": "GIT_ERROR", "error": (error.stderr or "").strip()}


def create_worktree(repo_dir, ticket_id, base_ref="HEAD", worktree_root=None):
    try:
        repo = Path(_git(repo_dir, "rev-parse", "--show-toplevel").stdout.rstrip("\r\n"))
    except subprocess.CalledProcessError:
        return {"ok": False, "reason": "INVALID_REPOSITORY"}
    safe_ticket = re.sub(r"[^a-zA-Z0-9_-]+", "-", ticket_id).strip("-")
    if not safe_ticket:
        return {"ok": False, "reason": "INVALID_TICKET_ID"}
    branch = f"agent/{safe_ticket}"
    root = Path(worktree_root) if worktree_root is not None else (
        repo.parent / ".agent_worktrees" / repo.name
    )
    path = (root / safe_ticket).resolve()
    try:
        commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}").stdout.strip()
        exists = _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
        if exists.returncode == 0:
            return {"ok": False, "reason": "BRANCH_EXISTS", "branch": branch}
        if path.exists():
            return {"ok": False, "reason": "WORKTREE_PATH_EXISTS", "worktree_path": str(path)}
        _git(repo, "worktree", "add", "-b", branch, "--", str(path), commit)
    except subprocess.CalledProcessError as error:
        return _git_error(error)
    return {"ok": True, "branch": branch, "worktree_path": str(path), "base_commit": commit}


def inspect_worktree(worktree_path):
    try:
        root = _git(worktree_path, "rev-parse", "--show-toplevel").stdout.rstrip("\r\n")
        if _path_key(root) != _path_key(worktree_path):
            return {"ok": False, "reason": "NOT_WORKTREE_ROOT"}
        head = _git(root, "rev-parse", "HEAD").stdout.strip()
        branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.strip()
        records = iter(_git(
            root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none",
        ).stdout.split("\0"))
        changed = []
        for record in records:
            if record:
                changed.append(record[3:])
                if "R" in record[:2] or "C" in record[:2]:
                    next(records)
        return {
            "ok": True, "branch": branch or "HEAD", "dirty": bool(changed),
            "changed_files": changed, "head_commit": head,
        }
    except subprocess.CalledProcessError as error:
        return _git_error(error)


def cleanup_worktree(repo_dir, worktree_path, delete_branch=False, force=False):
    path = Path(worktree_path).resolve()
    try:
        registered = _git(repo_dir, "worktree", "list", "--porcelain", "-z").stdout
        roots = [
            field[len("worktree "):]
            for field in registered.split("\0") if field.startswith("worktree ")
        ]
        if _path_key(path) not in {_path_key(root) for root in roots[1:]}:
            return {"ok": False, "reason": "NOT_LINKED_WORKTREE"}
        status = inspect_worktree(path)
        if not status["ok"]:
            return status
        if status["dirty"] and not force:
            return {"ok": False, "reason": "WORKTREE_DIRTY", "changed_files": status["changed_files"]}
        branch = status["branch"]
        _git(roots[0], "worktree", "remove", *(["--force"] if force else []), "--", str(path))
    except subprocess.CalledProcessError as error:
        return _git_error(error)
    try:
        _git(roots[0], "worktree", "prune")
        if delete_branch and branch != "HEAD":
            _git(roots[0], "branch", "-D" if force else "-d", "--", branch)
    except subprocess.CalledProcessError as error:
        return {**_git_error(error), "worktree_removed": True, "branch": branch}
    return {"ok": True, "worktree_path": str(path), "branch": branch}


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _cost_from_run(run):
    raw = run.get("est_cost_cny", run.get("cost_cny"))
    if raw is not None:
        return _number(raw)
    label = str(run.get("cost_label") or "")
    m = re.search(r"[¥￥]\s*([0-9]+(?:\.[0-9]+)?)", label)
    return _number(m.group(1)) if m else 0.0


def _project_ledger(telemetry_path):
    data = _load_json(telemetry_path, {})
    runs = data.get("runs", []) if isinstance(data, dict) else data
    groups = {}
    for run in runs if isinstance(runs, list) else []:
        if not isinstance(run, dict):
            continue
        project = str(run.get("project") or run.get("project_id") or "")
        agent = str(run.get("agent_key") or run.get("agent_id") or "")
        model = str(run.get("model") or "")
        row = groups.setdefault((project, agent, model), {
            "project": project, "agent_key": agent, "model": model, "runs": 0,
            "total_elapsed_sec": 0.0, "est_cost_cny": 0.0,
            "last_status": "", "last_run_at": "",
        })
        row["runs"] += 1
        row["total_elapsed_sec"] = round(row["total_elapsed_sec"] + _number(run.get("elapsed_sec")), 2)
        row["est_cost_cny"] = round(row["est_cost_cny"] + _cost_from_run(run), 4)
        stamp = str(run.get("finished_at") or run.get("last_run_at") or run.get("started_at") or "")
        if row["runs"] == 1 or stamp > row["last_run_at"]:
            row["last_run_at"] = stamp
            row["last_status"] = str(run.get("status") or "")
    return [groups[key] for key in sorted(groups)]


def build_runtime_ledger(
    locks_file, telemetry_path=None, max_parallel=DEFAULT_MAX_PARALLEL, idle_warn_sec=600,
):
    with _lock_table(locks_file) as locks:
        now = time.time()
        workers = []
        for lock in locks:
            if not _active(lock, now):
                continue
            age = now - lock["heartbeat_ts"]
            ttl = lock.get("ttl_sec", DEFAULT_TTL_SEC)
            if age < 0 or age >= ttl * 0.9:
                light = "RED"
            elif age > idle_warn_sec:
                light = "YELLOW"
            else:
                light = "GREEN"
            workers.append({**lock, "light": light})
    rows = _project_ledger(telemetry_path if telemetry_path is not None else DEFAULT_TELEMETRY_PATH)
    used = len(workers)
    return {
        "parallel_slots": {
            "used": used, "max": max_parallel, "available": max(0, max_parallel - used),
            "status": "FULL" if used >= max_parallel else "OK",
        },
        "workers": workers,
        "ledger_by_project": rows,
        "summary": {
            "active_workers": used,
            "idle_warnings": sum(row["light"] == "YELLOW" for row in workers),
            "total_tracked_runs": sum(row["runs"] for row in rows),
            "total_est_cost_cny": sum((row["est_cost_cny"] for row in rows), 0.0),
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--locks-file", type=Path, default=DEFAULT_LOCKS_FILE)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("lock-acquire", "lock-release", "lock-list", "reap", "wt-create",
                 "wt-status", "wt-cleanup", "ledger"):
        command = commands.add_parser(name)
        command.add_argument("--json", action="store_true", help="emit JSON")
        if name in {"lock-acquire", "lock-release", "lock-list", "reap", "ledger"}:
            command.add_argument("--locks-file", type=Path, default=argparse.SUPPRESS)
        if name in {"lock-acquire", "ledger"}:
            command.add_argument("--max-parallel", type=int, default=DEFAULT_MAX_PARALLEL)
        if name in {"lock-acquire", "wt-create"}:
            command.add_argument("--ticket-id", required=True)
        if name in {"wt-create", "wt-cleanup"}:
            command.add_argument("--repo-dir", default=".")
        if name in {"lock-acquire", "wt-status", "wt-cleanup"}:
            command.add_argument("--worktree-path", required=name != "lock-acquire", default="")
        if name == "lock-acquire":
            command.add_argument("--project", required=True)
            command.add_argument("--owner-agent", required=True)
            command.add_argument("--scope-path", "--scope-paths", action="extend", nargs="+", dest="scope_paths")
            command.add_argument("--ttl-sec", type=float, default=DEFAULT_TTL_SEC)
        elif name == "lock-release":
            command.add_argument("--lock-id", required=True)
        elif name == "wt-create":
            command.add_argument("--base-ref", default="HEAD")
            command.add_argument("--worktree-root", type=Path)
        elif name == "wt-cleanup":
            command.add_argument("--delete-branch", action="store_true")
            command.add_argument("--force", action="store_true")
        elif name == "ledger":
            command.add_argument("--telemetry-path", type=Path)
            command.add_argument("--idle-warn-sec", type=float, default=600)
    handlers = {
        "lock-acquire": acquire_lock, "lock-release": release_lock,
        "lock-list": list_locks, "reap": reap_stale_locks, "wt-create": create_worktree,
        "wt-status": inspect_worktree, "wt-cleanup": cleanup_worktree, "ledger": build_runtime_ledger,
    }
    options = vars(parser.parse_args(argv))
    handler = handlers[options.pop("command")]
    as_json = options.pop("json")
    if handler in (create_worktree, inspect_worktree, cleanup_worktree):
        options.pop("locks_file")
    try:
        result = handler(**options)
    except (OSError, ValueError) as error:
        result = {"ok": False, "reason": "INPUT_ERROR", "error": str(error)}
    indent = 2 if as_json else None
    payload = json.dumps(result, ensure_ascii=False, indent=indent)
    try:
        payload.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        payload = json.dumps(result, indent=indent)
    print(payload)
    return int(isinstance(result, dict) and not result.get("ok", True))


if __name__ == "__main__":
    raise SystemExit(main())
