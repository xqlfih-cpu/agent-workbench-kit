# AGENTS.md（v2.0 · 方案 A 冷静工程风，2026-12-09 升级）

**用法：把本文件复制到你正在开发的项目根目录，它就会对本仓库内所有 AI 编码助手（Antigravity / WorkBuddy / Cursor / Codex / Copilot）生效。**

UI 设计资产库位置：`<WORKSPACE_ROOT>\UI设计资产库\`（以下简称「资产库」）。

## 零、先判断域（比选框架更早）

本库有两套域，**技术栈与交互假设都不同，不要混用**：

| 域 | 编号前缀 | 技术栈 | 判断依据 |
|---|---|---|---|
| 桌面端 · 后台与工具型 Web | `B` / `P` / `F` | Tailwind + shadcn/ui + lucide-react | 表格、多列、鼠标操作 |
| **移动端 · 手机 H5 / App WebView** | `MB` / `MP` / `MF` | **零依赖单文件 HTML + 内联 CSS + CSS 变量** | 触屏、单列、一屏一功能 |

**移动端资产刻意不遵循第二条的技术栈约束**，理由见该节末尾的「移动端例外」。
先把域判断对，再谈框架和页面——选错域，后面全白做。

## 一、生成任何页面前的强制流程

**禁止直接开始写页面。** 必须按顺序执行：

1. 读 `<WORKSPACE_ROOT>\UI设计资产库\INDEX.md`，用其中的选型表确定：本项目用哪个**全局框架**、这个页面用哪个**标准页面模式**。
2. 读该模式的 `.md` 说明书，确认「使用约束」与「允许替换的内容」。
3. 读该模式的 `.html` 源码，理解区域结构与类名写法。
4. **在已有结构上做业务适配**：只替换字段、文案、列数、操作项与业务规则。
5. 若 `INDEX.md` 中没有合适的模式，先说明「现有资产为何不够」，再新建——新建时按 `_template/` 走，并在 `INDEX.md` 登记。

同一次会话中已经读过某个模式的文件，可复用该理解，无需重复读。

## 二、技术栈硬约束

- 只用 **shadcn/ui** 组件，不引入第二套 UI 库（MUI / Ant Design / Chakra / daisyUI / Mantine 均禁止）
- 优先复用 shadcn 官方 block，在此基础上改，不从空 `div` 搭页面
- 一律 **Tailwind CSS**；不写独立 CSS 文件、不用内联 `style`、不用 CSS-in-JS
- 颜色只用语义 token：`background`（微冷灰画布）`card`（纯白浮卡）`foreground` `muted` `muted-foreground` `accent` `primary`（深石墨黑主按钮）`brand`/`brand-soft`/`brand-border`（克制钴蓝焦点与选中态）`secondary` `border` `border-strong` `input` `ring`，以及 4 套柔和状态色 `success` / `warning` / `destructive` / `info`（含 `*-soft` / `*-border` / `*-foreground`）和 Diff 语义位 `diff-add-*` / `diff-del-*`。**禁止 hex / rgb / hsl 字面量，禁止随手挑色**
- 表面分层：桌面底色统一用 `bg-background`（微冷灰），浮卡统一用 `bg-card border border-border shadow-card`（或 `.surface-card`），嵌套次级面板用 `bg-muted/50`；支持 `.dark` 深色模式一键切换
- 间距只用 4px 倍数的刻度：`gap-2` `p-4` `p-6` `space-y-6`。禁止 `p-[13px]` `mt-[7px]` 这类任意值
- 默认**不使用渐变**。圆角走 `--radius` 派生（`rounded-md` / `rounded-xl`），阴影只允许用极轻的 `shadow-card` / `shadow-popover`（禁止厚重投影）
- 不用 emoji 做图标；图标统一用 lucide-react（原型页用 24×24 线性 SVG，`stroke-width="2"`）

### 移动端例外（只对 `MB` / `MP` / `MF` 资产有效）

上面这几条**不适用于移动端资产**，移动端按下面的规则：

- **零依赖单文件**：一个 HTML 里自带 `<style>`，只外链 `00-tokens/tokens-mobile.css`
- **不引 Tailwind、不引任何 CDN、不用 React** —— 目标是**双击即可离线打开**
- 颜色仍然只用语义 token（`background` `foreground` `muted` `muted-warm` `accent` `border` …），
  **禁止 hex 字面量**（token 定义在 `tokens-mobile.css` 里，页面里不写颜色值）
- 间距仍走 8px 刻度（4 的倍数），不用任意值
- 图标用**手写内联 SVG**（24×24、`stroke-width="2"`、`stroke="currentColor"`），不用 emoji、不用图标库
- 仍然**默认不用渐变**

**为什么例外**：移动端原型要能立刻在真机上试（同一个 WiFi 丢链接就能开），
一旦依赖 CDN，离线和内网环境就打不开，验证速度会崩。
这些资产的用途是**给人看效果 + 给 AI 看约束**，不是直接搬进工程。

**什么时候转成 Tailwind + shadcn**：真正接进工程时。
转换口径见 `README.md` §场景三。

## 三、页面结构与成品级防坍缩约束

- 每页只有一个主操作按钮（`variant="default"`），次要操作用 `outline`，行内/工具条用 `ghost`
- 按钮高度统一 `h-9`；输入框、下拉统一 `h-9`
- **防竖排铁律**：所有按钮、表头 `th`、状态徽标、编号列**强制加 `whitespace-nowrap`**，严禁中文操作词（如「详情」「驳回」）被挤压折成竖排两行
- **防按钮跳动铁律**：任何详情头 / 页头左右分布局，禁止 `flex-wrap` 导致右侧按钮掉到下一行；左侧标题区必须 `flex-1 min-w-0` + 单行截断 `truncate`，右侧操作区必须 `shrink-0 whitespace-nowrap`，切换条目时操作按钮坐标绝对锁定
- 页面级留白 `p-6`，区块间距 `space-y-6`，卡片内边距 `p-4`（指标/图表/表单卡片 `p-6`）
- 表格：表头 `h-10` 浅灰底 `bg-muted/40` 文字 `text-muted-foreground`，行 `py-3`，操作列右对齐且禁止折行
- 状态表达用「圆点 + 低饱和柔和底 + 细描边」的语义 badge（`success` 正常 / `warning` 待批 / `destructive` 异常 / `info` 同步），禁止高饱和大色块
- 图表与代码 Diff：趋势图必须带 Y 轴虚线网格、刻度、图例与数字标注（只用 `--chart-1..5`）；Diff 审查必须带行号槽（gutter）、`+N / -M` 统计与 `--diff-add-*` / `--diff-del-*` 语义色
- 任何列表都必须实现四种状态：加载、空、无筛选结果、异常

## 四、新增资产时

- HTML 示例必须能独立打开并正确渲染（`<WORKSPACE_ROOT>\UI设计资产库\00-tokens\tokens.css` + Tailwind CDN）
- 文件名格式 `编号-中文名称.html`，编号在 `INDEX.md` 中唯一
- 说明书必填：适用场景、不适用、设计约定、区域结构、使用约束、允许替换、业务替换示例
- 不要擅自改动已有资产的「禁止改动」项；确有必要，先提出，经确认后同步修改说明书

## 五、唯一权威声明

**本文件（`<WORKSPACE_ROOT>\UI设计资产库\AGENTS.md`）+ 同目录下的 `INDEX.md` 是前端与 UI 设计的唯一权威来源（Single Source of Truth）。**
用户级 `MEMORY.md`、`SOUL.md`、`USER.md` 及 `shadcn-ui` 技能只保留指向本资产库的指针与工程接线说明（如 `components.json` / shadcn MCP），不再各自维护一套重复的 UI 规则，避免多处漂移。
