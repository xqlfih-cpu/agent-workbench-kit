"""Python API and CLI for SYN-01 task governance."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unicodedata
from uuid import uuid4


DEFAULT_STORE = Path(__file__).with_name("lessons_registry.json")
LEVELS = ("low", "medium", "high")
TYPES = ("bugfix", "feature", "refactor", "batch", "research", "ui")
CATEGORIES = ("ui", "shell", "llm", "sync", "git", "security", "test", "general")
SEVERITIES = ("P0", "P1", "P2")
STATUSES = ("ACTIVE", "VERIFIED", "PROMOTED_TO_MEMORY", "RETIRED")


def _choice(name, value, choices):
    if value not in choices:
        raise ValueError(f"{name} 必须为 {' | '.join(choices)}")


def assess_task(files_count: int, coupling: str = "medium", est_rounds: int = 1,
                task_type: str = "feature", batch_items: int = 0,
                risk_level: str = "low", task_title: str = "",
                project_name: str = "") -> dict:
    """Recommend execution settings, task-tree 4-action routing, and copyable dispatch commands."""
    _choice("coupling", coupling, LEVELS)
    _choice("task_type", task_type, TYPES)
    _choice("risk_level", risk_level, LEVELS)
    for name, value, minimum in (
        ("files_count", files_count, 0), ("est_rounds", est_rounds, 1),
        ("batch_items", batch_items, 0),
    ):
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} 必须为不小于 {minimum} 的整数")

    parallel = False
    if task_type == "research":
        mode, engine = "RESEARCH_ONLINE", "wb_a_online_search"
        model, effort = "deepseek-v4.1-flash (联网)", "medium"
        multiplier, speedup = 0.6, "3.0x"
        reason = "调研分析类任务自动路由至云端 agent-primary 真实联网搜索执行（网页检索 + 事实核验），报告双端同步落盘。"
    elif task_type == "batch" or batch_items >= 5:
        mode, engine = "DEEPSEEK_BATCH", "deepseek_sub"
        model, effort = "deepseek-flash", "none"
        multiplier, speedup = 0.35, "4.0x"
        reason = "批处理任务或至少有 5 个批次项，适合并行/批量低成本处理。"
    elif 1 <= files_count <= 2 and risk_level == "low":
        mode, engine = "DIRECT_HUB", "brain_hub"
        model, effort = "Antigravity", "low"
        multiplier, speedup = 1.0, "1.0x"
        reason = "仅涉及 1–2 个低风险文件，由决策脑连贯直改（MERGE），避免转手损耗。"
    else:
        parallel = files_count >= 4 and coupling == "low" and task_type in ("feature", "refactor", "ui")
        if parallel:
            mode, engine = "PARALLEL_WORKTREE", "codex_parallel"
            multiplier, speedup = 2.4, "1.7x"
            reason = "涉及至少 4 个低耦合文件，可拆分到独立 Worktree 并行（硬锁 2 槽保 5h 额度）。"
        else:
            mode, engine = "CODEX_SOLO", "codex_dev"
            multiplier, speedup = 1.35, "1.0x"
            reason = "高/中耦合连贯任务由单个开发 Agent 合并上下文干到底（MERGE），减少转手丢细节。"
        use_astra = (risk_level == "high" and est_rounds >= 3) or (
            task_type == "refactor" and files_count >= 6
        )
        model = "gpt-6.3-astra" if use_astra else "gpt-6.2-sol"
        effort = "high" if use_astra or risk_level == "high" else "medium"

    review = risk_level == "high" or files_count >= 6 or parallel
    blind_review = review or risk_level == "medium" or (files_count >= 4 and task_type in ("feature", "refactor", "bugfix"))
    blind_proposal = risk_level == "high" and task_type in ("research", "refactor", "feature")
    gate_reason = "本工单需要人工复核与独立盲审。" if review else (
        "建议挂载独立只读盲审节点（只看真实 Diff 与反例）。" if blind_review else "本工单以自动测试验收为主，无需额外重型门禁。"
    )

    # 构建任务树四动作路由（源自 KB-02-046 任务树动态组队 + KB-02-047 盲审隔离）
    task_tree = []
    if blind_proposal:
        task_tree.append({
            "step": len(task_tree) + 1,
            "action": "PARALLEL",
            "label": "背对背方案盲提",
            "owner": "Antigravity + Codex/DeepSeek",
            "permission": "read_only",
            "note": "高风险架构/立项先背对背独立出方案、交叉挑刺防锚定，收敛后再写代码。",
        })
    elif task_type == "research":
        task_tree.append({
            "step": len(task_tree) + 1,
            "action": "PARALLEL",
            "label": "多源并行取证",
            "owner": "research 子 Agent / agent-primary",
            "permission": "read_only",
            "note": "可独立检索的维度并行铺开，收集完毕后收敛给主脑综合。",
        })

    if task_type != "research":
        exec_action = "PARALLEL" if (parallel or mode == "DEEPSEEK_BATCH") else "MERGE"
        exec_label = (
            "多槽位并行执行" if parallel else
            ("批量并发处理" if mode == "DEEPSEEK_BATCH" else "单人连贯实现（防转手）")
        )
        exec_perm = "workspace_write" if mode != "DEEPSEEK_BATCH" else "scoped_write"
        task_tree.append({
            "step": len(task_tree) + 1,
            "action": exec_action,
            "label": exec_label,
            "owner": f"{engine} ({model} · {effort})",
            "permission": exec_perm,
            "note": "节点持有最小写权限；执行完毕立即释放 Worktree/目录锁并跑客观回归测试。",
        })

    if blind_review:
        task_tree.append({
            "step": len(task_tree) + 1,
            "action": "ISOLATE",
            "label": "独立只读盲审",
            "owner": "独立只读审查者（Claude / research）",
            "permission": "read_only",
            "note": "把开发聊天过程挡在外面，只看真实 Diff、测试退出码与对抗反例，子权限严格只读。",
        })

    task_tree.append({
        "step": len(task_tree) + 1,
        "action": "HUMAN_GATE",
        "label": "人工验收与拍板",
        "owner": "Owner（最高担责人）",
        "permission": "human_approval",
        "note": "关键决策、旧知识修改、对外发布与最终验收一律由管理员拍板，权限随节点关闭回收。",
    })

    clean_title = str(task_title or "").strip()[:80] or f"{task_type} 任务（约 {files_count} 文件）"
    clean_proj = str(project_name or "").strip()[:80] or "<项目目录>"
    route_str = " → ".join(f"{n['action']}({n['label']})" for n in task_tree)
    dispatch_prompt = (
        f"请按 SYN-01 任务树执行「{clean_title}」（项目：{clean_proj}）："
        f"模式 {mode}（{model} · {effort}，并发上限 {2 if parallel else 1}），"
        f"路由：{route_str}。"
        + ("请强制按 ISOLATE 规则提供真实 Diff 与对抗测试验收。" if blind_review else "完成后请跑客观测试并回报结果。")
    )
    if mode in ("CODEX_SOLO", "PARALLEL_WORKTREE"):
        wt_flag = " --worktree" if parallel else ""
        cli_command = (
            f'python <WORKSPACE_ROOT>\\_dispatch\\dispatch_codex.py --project "{clean_proj}" '
            f'--task "{clean_title}" --model {model} --effort {effort}{wt_flag} '
            f'--verify-cmd "python -m unittest discover -s tests -v"'
        )
    elif mode == "DEEPSEEK_BATCH":
        cli_command = (
            f'python <WORKSPACE_ROOT>\\_dispatch\\run_dev_agent.py --project "{clean_proj}" '
            f'--task "{clean_title}" --model {model} --effort none'
        )
    elif mode == "RESEARCH_ONLINE":
        cli_command = (
            f'python <WORKSPACE_ROOT>\\_dispatch\\remote_task_worker.py --poll-cloud  '
            f'# 调研任务自动走云端 agent-primary 真实联网搜索并落盘 _dispatch/01_可行性报告/'
        )
    else:
        cli_command = f"# 本任务推荐由主脑鲲鹏直接处理（DIRECT_HUB），直接把上方「给鲲鹏指令」发给对话即可"

    return {
        "mode": mode,
        "recommended_engine": engine,
        "recommended_model": model,
        "recommended_effort": effort,
        "max_parallel": 2 if parallel else 1,
        "token_multiplier": multiplier,
        "estimated_speedup": speedup,
        "needs_review_gate": review,
        "needs_blind_review": blind_review,
        "needs_blind_proposal": blind_proposal,
        "task_tree": task_tree,
        "dispatch_prompt": dispatch_prompt,
        "cli_command": cli_command,
        "reasons": [reason, gate_reason],
    }


def _store_path(store_path):
    return (DEFAULT_STORE if store_path is None else Path(store_path)).resolve()


def _as_json(data):
    return json.dumps(data, ensure_ascii=False, indent=2)


def _read_lessons(path):
    try:
        with path.open(encoding="utf-8-sig") as source:
            lessons = json.load(source)
    except FileNotFoundError:
        return []
    if not isinstance(lessons, list) or any(not isinstance(item, dict) for item in lessons):
        raise ValueError("踩坑规则存储必须为 JSON 对象数组")
    return lessons


def _atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as target:
            temporary = Path(target.name)
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        deadline = time.monotonic() + 5
        while True:
            try:
                os.replace(temporary, path)
                temporary = None
                break
            except PermissionError:
                # Windows readers may briefly hold the destination open.
                if os.name != "nt" or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def _edit_lessons(path):
    """Keep the read/modify/replace cycle exclusive across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock file in place so waiting writers use the same file.
    with path.with_name(path.name + ".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)

        lessons = _read_lessons(path)
        before = _as_json(lessons)
        yield lessons
        after = _as_json(lessons)
        if after != before:
            _atomic_write(path, after + "\n")


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _normalized_symptom(symptom):
    return " ".join(unicodedata.normalize("NFKC", symptom).casefold().split())


def capture_lesson(project, category, severity, symptom, root_cause="",
                   guard_rule="", regression_check="", source_ticket="", store_path=None):
    """Capture a new lesson or merge a repeated occurrence."""
    _choice("category", category, CATEGORIES)
    _choice("severity", severity, SEVERITIES)
    project, symptom = project.strip(), symptom.strip()
    normalized = _normalized_symptom(symptom)
    if not project or not normalized:
        raise ValueError("project 和 symptom 不能为空")
    fields = {
        "root_cause": root_cause.strip(),
        "guard_rule": guard_rule.strip(),
        "regression_check": regression_check.strip(),
        "source_ticket": source_ticket.strip(),
    }
    with _edit_lessons(_store_path(store_path)) as lessons:
        now = _timestamp()
        for lesson in lessons:
            if (lesson["project"].lower() == project.lower()
                    and _normalized_symptom(lesson["symptom"]) == normalized):
                lesson["hit_count"] += 1
                lesson["updated_at"] = now
                if lesson["status"] == "RETIRED":
                    lesson["status"] = "ACTIVE"
                    lesson.pop("retired_reason", None)
                    lesson.pop("retired_on_model", None)
                if SEVERITIES.index(severity) < SEVERITIES.index(lesson["severity"]):
                    lesson["severity"] = severity
                for name, value in fields.items():
                    if value and not lesson[name]:
                        lesson[name] = value
                return lesson

        day = now[:10].replace("-", "")
        existing_ids = {lesson["lesson_id"] for lesson in lessons}
        while True:
            lesson_id = f"LSN-{day}-{uuid4().hex[:4].upper()}"
            if lesson_id not in existing_ids:
                break
        lesson = {
            "lesson_id": lesson_id, "created_at": now, "updated_at": now,
            "project": project, "category": category, "severity": severity,
            "symptom": symptom, "status": "ACTIVE", "hit_count": 1, **fields,
        }
        lessons.append(lesson)
        return lesson


def _ranked(lessons):
    return sorted(lessons, key=lambda item: (SEVERITIES.index(item["severity"]), -item["hit_count"]))


def list_lessons(store_path=None, project=None, category=None, status=None):
    """Filter lessons and sort by severity, then by occurrence count."""
    if category is not None:
        _choice("category", category, CATEGORIES)
    if status is not None:
        _choice("status", status, STATUSES)
    return _ranked(
        item for item in _read_lessons(_store_path(store_path))
        if (project is None or item["project"].lower() == project.strip().lower())
        and (category is None or item["category"] == category)
        and (status is None or item["status"] == status)
    )


def verify_lesson(lesson_id, store_path=None):
    """Set a lesson's status to VERIFIED."""
    with _edit_lessons(_store_path(store_path)) as lessons:
        for lesson in lessons:
            if lesson["lesson_id"] == lesson_id:
                if lesson["status"] != "VERIFIED":
                    lesson["status"] = "VERIFIED"
                    lesson["updated_at"] = _timestamp()
                return lesson
        raise ValueError(f"找不到踩坑规则 {lesson_id}")


def retire_lesson(lesson_id, reason="", model_version="", store_path=None):
    """Retire an obsolete model-patch lesson during Harness ablation (KB-02-049)."""
    with _edit_lessons(_store_path(store_path)) as lessons:
        for lesson in lessons:
            if lesson["lesson_id"] == lesson_id:
                lesson["status"] = "RETIRED"
                if reason.strip():
                    lesson["retired_reason"] = reason.strip()
                if model_version.strip():
                    lesson["retired_on_model"] = model_version.strip()
                lesson["updated_at"] = _timestamp()
                return lesson
        raise ValueError(f"找不到踩坑规则 {lesson_id}")


def _inline(value):
    return " ".join(value.split())


def _lesson_lines(lessons):
    lines = []
    for item in lessons:
        lines.append(f'- **{item["severity"]} · {item["lesson_id"]}**'
                     f'（{_inline(item["project"])}）{_inline(item["symptom"])}')
        for label, field in (
            ("根因", "root_cause"), ("防复发规则", "guard_rule"),
            ("回归检查", "regression_check"), ("来源工单", "source_ticket"),
        ):
            if item[field]:
                lines.append(f"  - {label} · {_inline(item[field])}")
    return lines or ["- 暂无匹配规则。"]


def _memory_markdown(lessons):
    return "\n".join(["## 踩坑与回归规则", "", *_lesson_lines(lessons), ""])


def export_memory_markdown(store_path=None, only_active=True, mark_promoted=False):
    """Render MEMORY.md content and optionally promote the exported lessons."""
    path = _store_path(store_path)
    if not mark_promoted:
        return _memory_markdown(list_lessons(path, status="ACTIVE" if only_active else None))

    with _edit_lessons(path) as lessons:
        selected = _ranked(
            item for item in lessons if item["status"] not in ("PROMOTED_TO_MEMORY", "RETIRED")
            and (not only_active or item["status"] == "ACTIVE")
        )
        markdown = _memory_markdown(selected)
        now = _timestamp()
        for item in selected:
            item["status"] = "PROMOTED_TO_MEMORY"
            item["updated_at"] = now
        return markdown


def summarize_governance(store_path=None):
    """Return status and classification counts plus the 10 most recent lessons."""
    lessons = _read_lessons(_store_path(store_path))
    statuses = {status: 0 for status in STATUSES}
    categories, severities = {}, {}
    for item in lessons:
        statuses[item["status"]] += 1
        category, severity = item["category"], item["severity"]
        categories[category] = categories.get(category, 0) + 1
        severities[severity] = severities.get(severity, 0) + 1
    recent = sorted(lessons, key=lambda item: item["updated_at"], reverse=True)[:10]
    return {
        "total": len(lessons), "active": statuses["ACTIVE"],
        "verified": statuses["VERIFIED"], "promoted": statuses["PROMOTED_TO_MEMORY"],
        "retired": statuses["RETIRED"],
        "by_category": categories, "by_severity": severities, "recent": recent,
    }


def render_ticket(title, project, goal, files_count, coupling="medium", est_rounds=1,
                  task_type="feature", batch_items=0, risk_level="low", store_path=None) -> str:
    """Render a Markdown ticket with matching project lessons and global P0 lessons."""
    assessment = assess_task(files_count, coupling, est_rounds, task_type, batch_items, risk_level)
    lessons = [
        item for item in list_lessons(store_path, status="ACTIVE")
        if item["project"].lower() == project.strip().lower() or item["severity"] == "P0"
    ]
    reasons = "\n".join(f"- {reason}" for reason in assessment["reasons"])
    safeguards = "\n".join(_lesson_lines(lessons))
    gate = ("是，提交验证证据后由决策脑安排人工复核。"
            if assessment["needs_review_gate"] else "否，按工单标准验收。")
    return f"""# 开发工单 · {title}

- 项目 · {project}

## 目标

{goal}

## 复杂度判定

- 模式 · {assessment["mode"]}
- 推荐引擎 / 模型 / 推理深度 · {assessment["recommended_engine"]} / {assessment["recommended_model"]} / {assessment["recommended_effort"]}
- 并行上限 · {assessment["max_parallel"]}
- 预估 Token 倍率 / 加速比 · {assessment["token_multiplier"]} / {assessment["estimated_speedup"]}
{reasons}

## 角色分工与人工门禁

- 决策脑确认工单范围并核对验收证据。
- 执行角色 {assessment["recommended_engine"]} 负责实现、自测和交付，遵守并行上限。
- 人工门禁 · {gate}

## 历史踩坑防复发清单

{safeguards}

## 客观验收命令

- [ ] 正常路径 · <填写本地验证命令>
- [ ] 异常拦截 · <填写本地回归命令>
"""


def _add_assessment_options(parser):
    parser.add_argument("--files", dest="files_count", type=int, required=True)
    parser.add_argument("--coupling", choices=LEVELS, default="medium")
    parser.add_argument("--rounds", dest="est_rounds", type=int, default=1)
    parser.add_argument("--type", dest="task_type", choices=TYPES, default="feature")
    parser.add_argument("--batch-items", type=int, default=0)
    parser.add_argument("--risk", dest="risk_level", choices=LEVELS, default="low")


def _cli_parser():
    parser = argparse.ArgumentParser(description="SYN-01 多 Agent 任务治理")
    parser.add_argument("--store", dest="store_path", type=Path)
    parser.add_argument("--json", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    assess = commands.add_parser("assess", help="评估任务复杂度")
    capture = commands.add_parser("capture", help="记录踩坑规则")
    listing = commands.add_parser("list", help="查询踩坑规则")
    verify = commands.add_parser("verify", help="标记规则已验证")
    retire = commands.add_parser("retire", help="模型升级消融后退场过时规则")
    export = commands.add_parser("export-memory", help="导出项目记忆")
    summary = commands.add_parser("summary", help="汇总规则状态")
    ticket = commands.add_parser("render-ticket", help="生成 Markdown 工单")
    for command in (assess, capture, listing, verify, retire, export, summary, ticket):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    for command in (capture, listing, verify, retire, export, summary, ticket):
        command.add_argument("--store", dest="store_path", type=Path, default=argparse.SUPPRESS)
    for command in (assess, ticket):
        _add_assessment_options(command)
    capture.add_argument("--project", required=True)
    capture.add_argument("--category", choices=CATEGORIES, required=True)
    capture.add_argument("--severity", choices=SEVERITIES, required=True)
    capture.add_argument("--symptom", required=True)
    for option in ("root-cause", "guard-rule", "regression-check", "source-ticket"):
        capture.add_argument(f"--{option}", default="")
    listing.add_argument("--project")
    listing.add_argument("--category", choices=CATEGORIES)
    listing.add_argument("--status", choices=STATUSES)
    verify.add_argument("--lesson-id", "--id", required=True)
    retire.add_argument("--lesson-id", "--id", required=True)
    retire.add_argument("--reason", default="")
    retire.add_argument("--model", dest="model_version", default="")
    export.add_argument("--all", dest="only_active", action="store_false")
    export.add_argument("--mark-promoted", action="store_true")
    ticket.add_argument("--title", required=True)
    ticket.add_argument("--project", required=True)
    ticket.add_argument("--goal", required=True)
    ticket.add_argument("--out", type=Path)
    return parser


def main(argv=None):
    parser = _cli_parser()
    options = vars(parser.parse_args(argv))
    command = options.pop("command")
    as_json = options.pop("json")
    destination = options.pop("out", None)
    actions = {
        "assess": assess_task, "capture": capture_lesson, "list": list_lessons,
        "verify": verify_lesson, "retire": retire_lesson, "export-memory": export_memory_markdown,
        "summary": summarize_governance, "render-ticket": render_ticket,
    }
    if command == "assess":
        options.pop("store_path")
    try:
        result = actions[command](**options)
        if destination is not None:
            if destination.resolve() == _store_path(options["store_path"]):
                raise ValueError("工单输出路径不能与踩坑规则存储路径相同")
            _atomic_write(destination, result)
        elif as_json or isinstance(result, dict):
            print(_as_json(result))
        elif isinstance(result, list):
            print("\n".join(_lesson_lines(result)))
        else:
            print(result, end="")
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"错误 · {error}\n")
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())

