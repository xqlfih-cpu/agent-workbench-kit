# CANVAS_SPEC_审批工作台_v1.0 — 个人多 Agent 轻量审批工作台（方案 C）画布规格书（已冻结）

> 状态：**`FROZEN (v2.0)`**（2026-12-09 正式拍板冻结：视觉采用 `UI设计资产库 v2.0 方案 A`；功能增补项目立项/验收按钮；后端部署于广州轻量云 `agent-primary` via `https://workbench.example.com/workbench/`）
> 所属工单：`M2-WP7` ｜ 唯一 UI 权威规范：`<WORKSPACE_ROOT>\UI设计资产库\AGENTS.md`（v2.0）+ `INDEX.md`

---

## 1. 交付物清单（严格分域，严禁混用）

| 域 | 画布文件 | 复用资产编号 | 打开方式 |
|---|---|---|---|
| **桌面端**（后台与工具型 Web） | `workbench_desktop_canvas.html` | `F01` 顶部导航 + `P04` 综合工作台 + `P03` 主从管理页 + `P01` 标准列表管理页 | 本地双击或浏览器打开（依赖 Tailwind CDN + `tokens.css`） |
| **移动端**（手机 H5 / App WebView） | `workbench_mobile_canvas.html` | `MF01` 底部标签栏 + `MP01` 列表页 + `MB01` 顶栏 | **零依赖单文件**，离线双击或手机局域网直开（仅外链 `tokens-mobile.css`） |
| **工程规范继承** | `AGENTS.md` | 复制自 `<WORKSPACE_ROOT>\UI设计资产库\AGENTS.md` | 开发 Agent 接入本目录自动生效 |

---

## 2. 核心设计约定与禁改红线

### 2.1 桌面端（`workbench_desktop_canvas.html`）
1. **全局外壳（`F01`）**：顶栏高度 `h-14`、导航项间距 `gap-1`、4 个平级一级导航（`工作台总览` / `待批修改审查` / `项目总控看板` / `审计与回滚`）、右上放 `global_stop` 急停闸门与当前审批人「良」。
2. **工作台总览（`P04`）**：严格按「含具体数字的人话摘要 → 4 指标卡（`md:grid-cols-4`）→ 2:1 趋势与待办」顺序，绝不放第 5 张指标卡，图表仅用语义 token 无渐变。
3. **待批修改审查（`P03`）**：左栏固定宽 `320px`（`w-80`），用 `border` 分隔而非阴影，选中态同时具备 `bg-accent` + `border-l-2 border-primary` 2px 左侧指示条；右栏原地切换不跳页，顶部动作最多 2 个（次按钮 `outline`「驳回」+ 唯一主按钮 `default`「批准并签发回执」），内置 Unified Diff 审查、四态切换（正常/加载/空/异常）与 `APP-*.json` 契约实时预览。
4. **项目总控看板 & 审计回滚（`P01`）**：表格头 `h-10`、行 `py-3`、操作列右对齐；状态统一「圆点 + 文字」badge；历史核销项支持「回滚快照」二次确认弹窗，直指 `kb_gatekeeper.py rollback-edit <EDIT-ID>`。

### 2.2 移动端（`workbench_mobile_canvas.html`）
1. **零外部依赖**：不引 Tailwind、CDN 或 React；仅外链 `tokens-mobile.css`；页面 CSS 内 **0 个 hex / rgb / hsl 字面量**；所有图标使用 24×24 手写内联 SVG（`stroke-width="2"`、`stroke="currentColor"`）。
2. **底部标签栏（`MF01`）**：3 个一级入口（`待审批` / `看板` / `回滚`），高度 `calc(var(--bar-tab) + var(--safe-bottom))`，点击区 ≥ `44px`（`--tap-min`），选中态仅用 `--accent` + 字重变化，无底色块/下划线，首屏不出现「设置」。
3. **列表密度（`MP01`）**：行高约 `80px`（一屏约 6 行），点整行进入详情内页；头栏右上仅放 1 个 32px 动作按钮。
4. **详情内页（`MB01`）**：高度固定 `--bar-top`（52px），左 32px 返回按钮，中间标题 + 10px 副标题保留「AI 修改提案 · 需人工确认」合规字样；**不挂底部标签栏**，底部固定 44px 拇指友好双按钮栏（`驳回` + `--accent` 主按钮 `批准并签发`）。

---

## 3. 已冻结云端架构与统一单向回执契约（State over Action）

> **核心安全与零冲突设计**：云端 `agent-primary` 工作台（`127.0.0.1:8910` + Nginx `https://workbench.example.com/workbench/`）对 `/data/agent-primary/projects/KnowledgeBase/` 与 `_dispatch/dispatch_board.json` **严格只读**；所有审批动作统一向 `/data/agent-primary/projects/_dispatch/approvals/web-workbench/APP-*.json` 写入单次不可变回执，由本机 `sync.py --apply-approvals` 单向拉回并核销，**100% 避免云端改文件触发同步隔离冲突，且绝不触碰 `/data/isolated-peer`**。

| 审批动作 | 回执 `kind` / `decision` | 云端写入位置 | 本机核销执行器 |
|---|---|---|---|
| 知识库旧文修改（批准/驳回） | `kind="KB_EDIT"`, `decision="APPROVE"\|"REJECT"` | `approvals/web-workbench/APP-*.json` | `kb_gatekeeper.py apply-approvals` |
| 历史旧版快照一键回滚 | `kind="KB_ROLLBACK"`, `decision="ROLLBACK"` | `approvals/web-workbench/APP-*.json` | `kb_gatekeeper.py apply-approvals` |
| **项目立项 / PRD 审批 / 验收 / 返工 / 暂停** | `kind="PROJECT_DECISION"`, `action="APPROVE_IDEA"\|"REJECT_IDEA"\|"APPROVE_PRD"\|"ACCEPT_PROJECT"\|"REQUEST_REWORK"\|"START_DEV"\|"PAUSE_PROJECT"` | `approvals/web-workbench/APP-*.json` | `_dispatch/board_dispatcher.py apply-approvals` |
| 全局急停开关 | `kind="GLOBAL_STOP"`, `value=true\|false` | `approvals/web-workbench/APP-*.json` | `_dispatch/board_dispatcher.py apply-approvals` |

---

## 4. 冻结决议记录（2026-12-09 确认）

1. **视觉基线**：已通过双主题肉眼对比选定 **方案 A（Vercel / Linear 冷静工程风 + 亮/暗双模式）**，`UI设计资产库` 已全套升至 v2.0。
2. **新增能力**：项目总控看板（桌面端 & 移动端）直接提供 **立项批准/驳回、PRD 放行、验收通过/退回返工、暂停/恢复** 按钮。
3. **部署形态**：零第三方依赖 Python 3.14 后端守护于云端 `agent-primary`（`127.0.0.1:8910`），经现有 `workbench.example.com` HTTPS Nginx 暴露于 `https://workbench.example.com/workbench/`，独立高熵访问口令鉴权（HttpOnly Cookie 会话，密钥仅存云端 `/etc/wb-workbench/auth.env`）。
