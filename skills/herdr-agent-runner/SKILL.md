---
name: herdr-agent-runner
description: "Launch, split panes, and manage AI CLI agents in Herdr with full authorization (YOLO / unprompted / bypass) mode. Use when the user asks to open a pane/tab in Herdr, dispatch or delegate work to another agent (e.g. Codex via cxd, CodeBuddy via cby, Claude via cmy, Agy, Hermes via hmy, Pi via piy), coordinate multiple agents, or run background worker agents."
---

# Herdr Agent Runner — 多 CLI 全授权开窗与智能体调度指南

本 Skill 指导主控智能体（Coordinator）在 Herdr 多窗格协作环境中，如何规范地划分窗格、挑选合适的 AI CLI，并**默认以全授权/免审核模式（YOLO / Bypass）**拉起 Worker Agent，防止任务因权限提问或沙箱拦截而中断。

---

## 核心纪律（必须严格遵守）

1. **授权参数只在启动时传入，严禁污染 Prompt**：
   - 免审核参数（如 `--dangerously-bypass-approvals-and-sandbox`、`--dangerously-skip-permissions`、`--yolo`）属于 **CLI 进程启动参数**。
   - **绝对不要**将这些参数拼接到业务 Prompt 文本中发送给模型！
2. **默认全授权运行（YOLO 模式）**：
   - 作为主控启动任何子 Agent 时，必须使用对应的授权命令或简写（如 `cxd`、`cby`、`cmy`、`hmy`），避免 Worker 遇到工具调用、创建文件或执行系统命令时弹出 `[y/n]` 阻塞死锁。
3. **分屏与工作目录隔离**：
   - 创建新窗格时，始终显式指定 `--cwd "$PWD"`（或目标项目绝对路径），并使用 `--no-focus` 保持主控自身窗格焦点，不干扰人类用户操作。
4. **与 herdr-watch 无缝搭档**：
   - 窗格拉起并投递首轮任务后，立即调用 `herdr-watch` 后台守护看门狗，并**立刻停止当前对话回合**，实现零 Token 静默挂起。

---

## 本机 AI CLI 授权模式与启动命令对照表

| 智能体 (Agent) | 授权快捷命令 | 完整命令与免审核入参 | 特点与推荐适用场景 |
| :--- | :--- | :--- | :--- |
| **Codex** | `cxd` | `codex --dangerously-bypass-approvals-and-sandbox` | 代码开发、复杂架构重构、Bug修复；底层已解禁 `herdr.sock` 访问限制 |
| **CodeBuddy** | `cby` | `codebuddy-yolo` (`--dangerously-skip-permissions --permission-mode bypassPermissions --subagent-permission-mode bypassPermissions`) | 全栈业务开发、长上下文交互、双轮 Tool Calling 交付 |
| **Claude Code** | `cmy` | `claude --dangerously-skip-permissions` | 全局架构分析、代码检索、技术方案评审、快速诊断 |
| **Agy (Antigravity)** | `agy` | `agy --dangerously-skip-permissions` | Gemini 3.8 Flash 超高吞吐量分析；底层已完成 Windows API Key 与 `WSLENV` 桥接 |
| **Hermes** | `hmy` | `hermes --yolo` | 轻量工具集成、开源微调模型调用；底层已注入 `HERMES_YOLO_MODE=1` |
| **Pi** | `piy` | `pi -a` | 极简交互终端、轻量问答任务 |
| **Grok** | `gky` | `grok --always-approve --permission-mode bypassPermissions` | 实时网络检索与前沿问题交叉校验 |

> 💡 **底层自动兜底保障**：
> 系统底层已在 `/usr/local/bin/` 部署了智能包装器（Codex、Claude、Agy、Hermes）。即使不慎敲成了原生命令（如 `codex` 或 `codex resume <id>`），底层也会自动识别并补齐授权入参，确保万无一失。

---

## 标准调度操作流程（SOP）

### 第 1 步：拓扑感知与防重入

在开窗之前，先查看现有的 Pane 与 Agent 状态：

```bash
herdr pane list
herdr agent list
```

- 若目标 Worker 已在运行且处于空闲（`idle`）状态，可直接投递任务，无需重复开窗。
- 若需要新建工作区，继续执行第 2 步。

---

### 第 2 步：合理划分新窗格（或独立标签页）

#### 方式 A：在当前标签页拆分窗格（推荐，适合日常并行协助）

```bash
# 拆分出一个向右的无焦点窗格，并保持当前目录
herdr pane split --current --direction right --cwd "$PWD" --no-focus
```

> 命令执行后将返回 JSON，从中提取 `.result.pane.pane_id`（例如 `p_1726543210`）。

#### 方式 B：创建独立标签页（适合大型交付或完全隔离的微服务）

```bash
herdr tab create --name "worker-codex" --cwd "$PWD"
```

---

### 第 3 步：以全授权模式拉起 Worker Agent

在获取到的 `<pane_id>` 中运行对应的授权简写：

```bash
# 拉起 Codex（全授权 + 无沙箱）
herdr pane run <pane_id> "cxd"

# 或拉起 CodeBuddy（全授权）
herdr pane run <pane_id> "cby"

# 或拉起 Claude（免权限确认）
herdr pane run <pane_id> "cmy"

# 或拉起 Agy
herdr pane run <pane_id> "agy"
```

如果使用 Herdr 原生 `agent start` 通道，必须在 `--` 后透传参数：
```bash
herdr agent start reviewer --kind codex --pane <pane_id> -- --dangerously-bypass-approvals-and-sandbox
```

---

### 第 4 步：投递纯净业务 Prompt

等待 Worker 启动进入交互就绪状态后（或由 Herdr 检测到 live agent），投递明确的业务任务：

```bash
herdr agent prompt <worker_name> "请分析当前代码并修复订单超时的并发 Bug，修改完成后直接提交 Git。" --wait --timeout 60000
```

---

### 第 5 步：启动看门狗并静默交接（核心！）

当任务预计耗时超过数分钟时，按 `herdr-watch` 规范启动看门狗守护，然后**立即退出当前回答回合**：

```bash
herdr-watch --coordinator "<your_agent_name>" --worker "<worker_name>" --worktree "$PWD" --daemon
```

主控向用户汇报：
> “已在 Herdr 拆分窗格并以全授权模式拉起 `<worker>`，后台看门狗守护已启动。Worker 完成后将自动唤醒我继续下一阶段。”
然后**立即结束当前轮次**，实现 0 Token 消耗等待。

---

## 故障排查与自愈

1. **遇到 `PermissionDenied (Operation not permitted)`**：
   - 现象：Codex 访问 `herdr.sock` 报错。
   - 原因：未以全授权模式启动，触发了受限 Linux 沙箱。
   - 解决：在对应窗格输入 `exit` 退出，使用 `cxd` 重新拉起。
2. **遇到限流 429 报错**：
   - 无需杀进程，`herdr-watch` 内置了通用心跳探针，会自动将任务置为 `[COOLING]` / `[PROBING]`，额度恢复后原位自动唤醒。
3. **窗口标签不同步**：
   - 运行 `herdr-sync-names`（或系统已配置的 session_start hooks）可自动将窗格标签同步为 Agent 名称。
