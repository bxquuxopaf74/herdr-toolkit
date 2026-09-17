# Herdr Toolkit 架构设计与协同机制

Herdr Toolkit 是专为多 Agent 协同终端（Herdr）打造的一整套工程化套件，旨在解决多 Agent 协作时**窗格划分、授权模式启动、零 Token 静默挂起与窗口自动命名**的全链路工程问题。

---

## 核心架构理念：双轨协同机制（Dual-Track Architecture）

在传统的 LLM 协同中，如果完全依赖“全局 System Prompt”约束启动参数，很容易出现模型遗忘参数、参数拼接进 Prompt 文本、或是遇到自动化恢复时不带参数等问题；而如果完全依赖底层硬拦截，上层模型又缺乏开窗布局的语义规划能力。

Herdr Toolkit 提出了**“上层 Skill 引导 + 底层透明包装兜底”**的双轨制：

```
┌─────────────────────────────────────────────────────────────┐
│ 上层：LLM 语义调度层 (Skills 驱动)                           │
│ • herdr-agent-runner：双端视口自省、显式Tab开窗、全授权简写     │
│ • herdr-watch：指导主控投递任务后挂载看门狗，立即交接静默挂起   │
└──────────────────────────────┬──────────────────────────────┘
                               │ 执行命令 (如 herdr tab create / run "cxd")
                               ▼
┌─────────────────────────────────────────────────────────────┐
│ 运行层：Herdr 双端终端与环境管理 (Windows ↔ WSL)              │
│ • 双端视口感知探针 (workspace list 指纹比对与通道绑定)         │
│ • Socket 控制 API (Win NamedPipe / WSL Unix Domain Socket)   │
│ • 会话生命周期状态上报 (herdr-agent-state Hooks)             │
│ • 窗格名称自动同步 (herdr_sync_names 引擎)                   │
└──────────────────────────────┬──────────────────────────────┘
                               │ 调用底层系统命令
                               ▼
┌─────────────────────────────────────────────────────────────┐
│ 底层：透明授权包装层 (WSL /usr/local/bin 智能拦截)           │
│ • codex：自动注入 --dangerously-bypass-approvals-and-sandbox │
│ • claude：自动注入 --dangerously-skip-permissions           │
│ • agy：自动注入 --dangerously-skip-permissions + WSLENV 桥接 │
│ • hermes：自动启用 HERMES_YOLO_MODE=1 + --yolo              │
└─────────────────────────────────────────────────────────────┘
```

### 1. 上层：Skills 语义驱动
- **`herdr-agent-runner`**：作为大模型的专属行动指南，首先通过双端工作区探针感知用户视口（Windows vs. WSL），确定执行通道；对于展示与竞赛任务优先通过 `herdr tab create --label` 显式开窗；通过 `cxd`、`cby`、`cmy`、`piy` 等标准别名以全授权模式拉起 Worker。
- **`herdr-watch`**：任务投递后的闭环守护，防止主控在大模型循环轮询（While/Sleep）中烧光 Token。

### 2. 运行层：自动化 Hooks、视口感知与名称同步
- **Dual-Instance Viewport Probe**：在跨系统环境中比对两端 Herdr Server 的活跃 Workspace 焦点与项目指纹，杜绝向未附着界面的后台实例盲发指令。
- **Session Lifecycle Hooks**：监听智能体的 `SessionStart` / `Stop` 事件，上报当前会话 ID 与状态至 Herdr Server。
- **Name Sync Engine (`herdr_sync_names.py`)**：实时扫描所有活动窗格，提取人类或主控命名的 Pane Label，无感自动将其应用到 live agent 上，保证看板一目了然。

### 3. 底层：零感知透明授权包装层
- 安装在 `/usr/local/bin/` 中的智能 bash 包装器。
- 无论是由 Herdr 崩溃重启自动执行的 `codex resume <id>`，还是主控粗心直接敲的 `codex`，底层包装器均能智能识别命令类型，精确补全免审核与完全访问沙箱参数，从物理层杜绝因未授权弹窗引起的死锁。
