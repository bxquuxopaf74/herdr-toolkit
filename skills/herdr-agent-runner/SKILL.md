---
name: herdr-agent-runner
description: "Launch, split panes, and manage AI CLI agents in Herdr with full authorization (YOLO / unprompted / bypass) mode and dual-environment (Windows/WSL) viewport awareness. Use when the user asks to open a pane/tab in Herdr, dispatch or delegate work to another agent (e.g. Codex via cxd, CodeBuddy via cby, Claude via cmy, Agy, Hermes via hmy, Pi via piy), coordinate multiple agents, or run background worker agents."
---

# Herdr Agent Runner — 多 CLI 全授权开窗与智能体调度指南

本 Skill 指导主控智能体（Coordinator）在 Herdr 多窗格协作环境中，如何**精准感知用户实际视口环境（Windows vs. WSL）**、规范地划分显式窗口与窗格、挑选合适的 AI CLI，并**默认以全授权/免审核模式（YOLO / Bypass）**拉起 Worker Agent，防止任务因权限提问、沙箱拦截或环境错位而中断或隐形。

---

## 核心纪律（必须严格遵守）

1. **环境自省与视口对齐（严禁跨环境盲操）**：
   - 在 Windows + WSL 双轨环境中，两端各拥有独立的 Herdr Server 实例与 Unix/Named Pipe Socket，彼此状态完全隔离！
   - **宿主 Shell 平台自省（核心铁律）**：主控首先自省当前执行环境。若当前在 **Linux / WSL 本机 shell**（如 WSL bash、Linux bash/zsh），**直接使用本机 `herdr` 命令**，严禁误调用 `wsl -e` 或 `wsl.exe`；仅当主控运行在 **Windows PowerShell** 时，才允许且必要使用 `wsl.exe` 进行跨环境探测与执行。
   - **容错探针与无 WSL 优雅降级**：在 Windows PowerShell 下执行双端探针时，若 WSL 未安装或不可用，自动平滑降级仅使用 Windows 原生 `herdr`；绝不把单端探针失败当作调度任务失败！
   - 严禁在用户看不到的后台另一侧静默建窗。
2. **显式呈现优先（Tab Label 优于隐形分屏）**：
   - 多 Agent 协同、算法/方案竞技、测试对比或需要人类用户肉眼查验解题过程的任务，**必须优先使用独立标签页（`herdr tab create --label <name>`）**。
   - 显式标签能够立即在用户终端顶部的标签栏中渲染出 `1 | 2: agy | 3: cxd`，且各 Agent 独占完整终端宽度，避免小分屏挤压引发 TUI 渲染崩溃。
3. **授权参数只在启动时传入，严禁污染 Prompt**：
   - 免审核参数（如 `--dangerously-bypass-approvals-and-sandbox`、`--dangerously-skip-permissions`、`--yolo`）属于 **CLI 进程启动参数**。
   - **绝对不要**将这些参数拼接到业务 Prompt 文本中发送给模型！
4. **默认全授权运行（YOLO 模式）**：
   - 作为主控启动任何子 Agent 时，必须使用对应的授权命令或简写（如 `cxd`、`cby`、`cmy`、`hmy`），避免 Worker 遇到工具调用、创建文件或执行系统命令时弹出 `[y/n]` 阻塞死锁。
5. **工作目录隔离与无干扰保持**：
   - 创建新窗口/窗格时，始终显式指定当前工作目录绝对路径，并使用 `--no-focus` 保持主控自身窗格焦点，不干扰人类用户操作。
6. **与 herdr-watch 无缝搭档**：
   - 窗口拉起并投递首轮任务后，立即调用 `herdr-watch` 后台守护看门狗，并**立刻停止当前对话回合**，实现零 Token 静默挂起。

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
| **Copilot** | `cpy` | `copilot --allow-all` | GitHub 官方生态、多模型灵活切换（GPT/Claude）、跨仓库检索 |

> 💡 **底层自动兜底保障**：
> 系统底层已在 `/usr/local/bin/` 部署了智能包装器（Codex、Claude、Agy、Hermes、Copilot）。即使不慎敲成了原生命令（如 `codex`、`copilot` 或 `codex resume <id>`），底层也会自动识别并补齐授权入参，确保万无一失。

---

## 标准调度操作流程（SOP）

```mermaid
flowchart TD
    A["主控接收开窗/调度指令"] --> B["第 0 步：环境感知与视口通道裁决"]
    B --> C{"主控当前宿主 Shell 平台？"}
    C -->|"Linux / WSL 本机 Shell"| D["锁定本机通道：直接 herdr ...<br/>（严禁误调用 wsl -e）"]
    C -->|"Windows PowerShell"| E{"视口通道探针（容错探针）"}
    E -->|"WSL 可用且匹配 focused"| F["锁定 WSL 通道<br/>前缀: wsl.exe -e bash -ic '...'"]
    E -->|"Win 端匹配 focused 或 WSL 未安装/不可用"| G["锁定 Windows 原生通道<br/>前缀: herdr ..."]
    D --> H["第 1 步：拓扑感知与防重入"]
    F --> H
    G --> H
    H --> I{"任务性质判定"}
    I -->|"独立展示 / 竞赛 / 需肉眼查验"| J["第 2 步 方式 A：创建独立显式 Tab<br/>herdr tab create --label <name>"]
    I -->|"轻量日常协助 / 单页多视口"| K["第 2 步 方式 B：拆分 Pane 并命名<br/>herdr pane split + rename + hsync"]
    J --> L["第 3 步：全授权拉起 Worker (cxd/cby/...)"]
    K --> L
    L --> M["第 4 步：投递纯净业务 Prompt"]
    M --> N["第 5 步：启动 herdr-watch 守护并退出回合"]
```

---

### 第 0 步：环境探针与视口通道裁决（关键！）

在执行任何 Herdr 指令前，主控必须自省当前所在的宿主 Shell 平台，并确定通信通道：

#### 场景 A：主控运行在 Linux / WSL 本机 Shell（如 WSL bash、Linux bash/zsh）
- **核心纪律**：**本机 shell 直接使用 `herdr` 命令，严禁误调用 `wsl -e` 或 `wsl.exe`！**
- **拓扑查询**：
  ```bash
  # 本机 shell 直接查询，无任何 wsl 前缀
  herdr workspace list
  ```
- **执行规范**：
  - 后续所有开窗、拆分、拉起、Prompt 指令均直接执行 `herdr ...`；
  - 工作路径保持 Linux/WSL 原生路径格式（如 `/home/ubuntu/...`、`/mnt/d/...`）；
  - Worker 直接调用预置别名（`cxd`, `cby`, `piy`, `agy` 等）。

#### 场景 B：主控运行在 Windows PowerShell
- **核心纪律**：两端各拥有独立的 Herdr Server 实例，需通过双端探针判定用户当前前台视口（**仅 Windows PowerShell 可使用 `wsl.exe`**）：
  ```powershell
  # 1. 查询 Windows 原生 Herdr 拓扑
  herdr workspace list

  # 2. 查询 WSL 内部 Herdr 拓扑（若安装并可用；容错探针）
  wsl.exe -e bash -ic 'herdr workspace list'
  ```
- **容错探针与优雅降级纪律（关键！）**：
  1. **不把单端探针失败当任务失败**：
     - 若 `wsl.exe` 报命令不存在、找不到发行版、未启用虚拟机或超时，**属于正常的单端缺失，绝不是调度任务失败**！严禁因此中断任务或向用户报错；
     - 若某一端探针返回非 0 或不可用，视为该端无可用活跃工作区，平滑回退至可用的一端。
  2. **WSL 未安装 / 不可用时自动降级**：
     - 若机器未安装 WSL，或 WSL 内部未运行 Herdr，自动降级为**纯 Windows 原生模式**，直接使用 Windows 原生 `herdr ...` 执行后续所有操作。
- **裁决规则**：
  1. **比对项目名称与焦点**：比对当前项目目录名与两端返回的 `label`，重点观察 `focused: true` 的活跃工作区。
  2. **通道执行规范**：
     - **若判定前台绑定为 WSL**（WSL 探针成功、包含匹配项目且聚焦）：
       - 所有 Herdr 命令必须加上前缀：`wsl.exe -e bash -ic "herdr ..."`
       - 工作路径转为 WSL 格式（如 `/mnt/d/...`）
       - Worker 调用 WSL 预置别名（`cxd`, `cby`, `piy`, `agy` 等）
     - **若判定前台绑定为 Windows**（或 WSL 未安装/不可用）：
       - 直接在 PowerShell 执行 `herdr ...`
       - 工作路径保持 Windows 原生格式（如 `D:\...`）

---

### 第 1 步：拓扑感知与防重入

在已锁定的通道中，检查现有的 Tab、Pane 与 Agent 状态：

```bash
# 在已锁定的通道中执行
herdr workspace list
herdr tab list --workspace <workspace_id>
herdr pane list
herdr agent list
```

- 若目标 Worker 已在运行且处于空闲（`idle`）状态，可直接投递任务，无需重复开窗。
- 若需要新建工作区，继续执行第 2 步。

---

如果已安装 `herdr-quota`，派发前可用 `herdr-quota route --dry-run --task implement --difficulty standard --task-id issue-42` 选择符合任务能力要求的模型。将 `issue-42` 换成本次任务的稳定编号，同优先级的模型按配置权重分配，重试沿用原编号。按 `selected.argv` 启动 Worker，并把 `selected.watch_args` 传给 `herdr-watch`。如果没有合格候选，保留任务的能力要求并等待额度恢复或调整可用配置。

### 第 2 步：显式开窗与窗格划分

#### 方式 A：创建独立显式标签页（强力推荐，多 Agent 竞技/展示标配）

对于用户要求开启新窗口、多个 Agent 竞赛做题、或需要肉眼清晰比对的场景，**必须使用带 `--label` 的独立标签页**：

```bash
# 在已裁决的工作区中创建带显式标签的 Tab
herdr tab create --workspace <workspace_id> --label "agy" --cwd "<project_path>"
herdr tab create --workspace <workspace_id> --label "cxd" --cwd "<project_path>"
```

> **视觉收益**：用户屏幕顶部的标签栏会立即呈现出 `1 | 2: agy | 3: cxd`，用户点击即可无缝切换，且各终端独占 100% 宽度，绝不出现 TUI 布局溢出。

#### 方式 B：在当前标签页拆分窗格（辅助分屏）

适合轻量并行辅助或主控与子智能体同屏参照：

```bash
# 拆分出一个向右的无焦点窗格
herdr pane split --current --direction right --cwd "<project_path>" --no-focus
# 立即为新窗格命名并同步
herdr pane rename <pane_id> "worker-cxd"
hsync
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
或者通过输入流投递：
```bash
herdr pane send-text <pane_id> "$PROMPT"
herdr pane send-keys <pane_id> enter
```

---

### 第 5 步：启动看门狗并静默交接（核心！）

当任务预计耗时超过数分钟时，按 `herdr-watch` 规范启动看门狗守护，然后**立即退出当前回答回合**：

Windows PowerShell：
```powershell
herdr-watch --coordinator "$env:HERDR_PANE_ID" --worker "<worker_name>" --worktree "$PWD" --daemon
```

WSL / Linux：
```bash
herdr-watch --coordinator "$HERDR_PANE_ID" --worker "<worker_name>" --worktree "$PWD" --daemon
```

> ⚠️ **监工标识纪律（必须使用唯一 `pane_id`，严禁通用 CLI 名称）**：
> 1. **唯一标识**：`--coordinator` 参数**必须传入唯一的 `pane_id`**（如 WSL: `$HERDR_PANE_ID`，Windows PowerShell: `$env:HERDR_PANE_ID`，或通过 `herdr pane current` 获取的 `w0:p8`）。
> 2. **严禁使用通用 CLI 名称**：**绝对不要**传 `codex`、`claude`、`agy` 等工具类型名！因为同一台机器往往并发运行多个同类 CLI 实例（例如同机多个 codex），通用类型名既无法匹配具体的 Agent Name，又存在多实例歧义，会导致 `herdr agent prompt` 报 `agent_not_found` 并彻底丢失完成通知。
> 3. **重启与失效接管**：若主控终端发生重启或会话断开导致原有 pane 失效，新主控无需杀死 Worker，直接使用当前新窗格执行接管即可无缝重新绑定唤醒通道：
>    - Windows PowerShell:
>      ```powershell
>      herdr-watch takeover <worker_name> -c "$env:HERDR_PANE_ID"
>      ```
>    - WSL / Linux:
>      ```bash
>      herdr-watch takeover <worker_name> -c "$HERDR_PANE_ID"
>      ```
> 4. **通知失败双层保底**：看门狗先尝试原生 `agent prompt` 唤醒；若返回非 0 或未就绪，自动回退到底层 `pane send-text` + `Enter` 注入。若通知最终无法送达（如监工已被销毁），任务会在大盘标注 `[通知未送达]` 并详细记录错误日志，绝不静默假成功。

主控向用户汇报：
> “已在 Herdr 显式创建标签页并以全授权模式拉起 `<worker>`，后台看门狗守护已启动（监工: `$HERDR_PANE_ID` / `$env:HERDR_PANE_ID`）。Worker 完成后将自动唤醒我继续下一阶段。”
然后**立即结束当前轮次**，实现 0 Token 消耗等待。

---

## 故障排查与自愈

1. **用户反馈“看不到新窗口 / 界面没有任何变化”**：
   - **根因**：发生跨环境错位！主控将命令发送到了未连接前台界面的 Herdr 实例（例如主控在 Windows 执行了指令，而用户的 Windows Terminal 前台实际运行在 WSL 内的 Herdr 客户端）。
   - **自愈**：
     1. 自省当前宿主 Shell：若在 Linux / WSL 本机 shell，确保直接使用本机 `herdr`，严禁误调用 `wsl -e`；
     2. 若在 Windows PowerShell，执行“第 0 步”双端探针，比对 WSL 和 Windows 两端的 `herdr workspace list`；若 WSL 未安装/不可用，自动平滑降级为仅用 Windows 原生 `herdr`，绝不把单端探针失败当任务失败；
     3. 找到包含用户当前项目、且当前状态为活跃的前台 `workspace_id`；
     4. 切换为对应通道（Windows PowerShell 下若目标为 WSL 前台且 WSL 可用使用 `wsl.exe -e bash -ic '...'`；若主控在 Linux/WSL 或机器无 WSL 则直接使用 `herdr ...`），重新创建带 `--label` 的 Tab。
2. **遇到 `PermissionDenied (Operation not permitted)`**：
   - 现象：Codex 访问 `herdr.sock` 报错。
   - 原因：未以全授权模式启动，触发了受限 Linux 沙箱。
   - 解决：在对应窗格输入 `exit` 退出，使用 `cxd` 重新拉起。
3. **遇到限流 429 报错**：
   - 无需杀进程，`herdr-watch` 内置了通用心跳探针，会自动将任务置为 `[COOLING]` / `[PROBING]`，额度恢复后原位自动唤醒。
4. **窗口标签不同步**：
   - 运行 `herdr-sync-names`（或系统已配置的 session_start hooks）可自动将窗格标签同步为 Agent 名称。
5. **看门狗通知失败或未唤醒主控（得到 `agent_not_found`）**：
   - **根因**：启动看门狗时误将 `--coordinator` 设为 `codex`、`claude` 等通用类型名，或原监工 pane 已失效，同机多实例冲突导致无法寻址。
   - **自愈**：
     1. 立即运行 `herdr-watch ps`，确认当前任务是否显示 `[通知未送达]` 及交付详情；
     2. 检查当前主控窗格实际 `pane_id`（通过 `echo $HERDR_PANE_ID` 或 `herdr pane current`）；
     3. 运行 `herdr-watch takeover <worker> -c "$HERDR_PANE_ID"`（Windows PowerShell 下使用 `-c "$env:HERDR_PANE_ID"`）重新接管监工，或直接读取 Worker 的报告/提交完成后续验收。
