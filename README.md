# Herdr Toolkit 🚀

> **Herdr 多智能体协同与免审核授权工程化全套套件**
> 一键开窗分屏、全量 AI CLI 自动全授权启动（YOLO Mode）、零 Token 看门狗守护与窗格自动重命名。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: Windows & WSL](https://img.shields.io/badge/Platform-Windows%20%7C%20WSL-informational.svg)](#)

---

## 🌟 为什么需要 Herdr Toolkit？

在多 Agent 协同体系中，主控常常需要将任务派发给子 Agent（如 Codex、CodeBuddy、Claude Code、Agy 等）。传统协作存在几个痛点：
1. **交互确认死锁**：Worker 遇到写文件、执行 bash、网络访问时弹出确认提问，无人值守时流程永久中断；
2. **沙箱阻断通信**：默认 Linux 沙箱会阻止子 Agent 访问 `herdr.sock`，导致 Herdr 内部命令报错崩毁；
3. **全局 Prompt 污染**：在全局规则里堆砌细碎的 `--dangerously-bypass-*` 参数既浪费 Token，又容易被模型遗忘；
4. **Token 燃烧等待**：主控为了等 Worker 完成，不断发消息轮询（Sleep/While），几轮下来就耗尽上下文。

**Herdr Toolkit 采用“上层 Skill 调度 + 零 Token 看门狗 + 底层透明授权包装”的三位一体工程架构，彻底解决上述所有痛点！**

---

## 🧩 核心功能与模块组件

```
herdr-toolkit/
├── core/                              # Python 核心服务引擎
│   ├── herdr_watch.py                 # 看门狗守护引擎（零 Token 等待、429 自愈、心跳探活）
│   └── herdr_sync_names.py            # 实时根据 Pane 标签自动同步 Agent 名称
├── hooks/                             # 会话生命周期与名称同步 Hooks
│   ├── herdr-agent-name-sync.*        # Session 启动自动触发名称同步 (Shell / PS1)
│   └── herdr-agent-state.*           # 会话状态上报 (Shell / PS1)
├── wrappers/                          # 智能授权透明包装器 (部署于 /usr/local/bin，自带 WSL / 原生 Linux 判定)
│   ├── codex                          # 自动注入 --dangerously-bypass-approvals-and-sandbox
│   ├── claude                         # 自动注入 --dangerously-skip-permissions
│   ├── agy                            # 自动注入 --dangerously-skip-permissions；WSL 透传 agy.exe，原生 Linux 调用 antigravity
│   ├── copilot                        # 自动注入 --allow-all 与 YOLO 模式
│   └── hermes                         # 自动注入 --yolo 与 HERMES_YOLO_MODE=1
├── bin/                               # 命令行快速入口
│   ├── herdr-watch / .cmd             # 看门狗执行入口
│   └── herdr-sync-names / .cmd        # 名称同步执行入口
├── skills/                            # 大模型专用能力包 (可被 CC Switch 统一分发)
│   ├── herdr-agent-runner/            # 【调度指导】分屏、开窗、挑选 CLI 授权简写
│   └── herdr-watch/                   # 【守望指导】0 Token 静默挂起、完成自愈唤醒
├── scripts/                           # 一键自动化运维
│   ├── install.ps1 / .sh              # Windows / WSL 一键安装
│   └── uninstall.ps1 / .sh            # Windows / WSL 一键卸载
└── docs/                              # 详尽设计与运维文档
    ├── 01-architecture.md             # 架构设计与双轨制深度剖析
    ├── 02-cli-matrix.md               # 全量 CLI 授权命令与使用矩阵
    └── 03-troubleshooting.md          # 疑难杂症与自愈速查
```

---

## 🚀 快速安装与配置

### 1. Windows 环境安装
以管理员权限或当前用户打开 PowerShell：
```powershell
cd D:\ai-coding\herdr-toolkit\scripts
.\install.ps1
```
> **安装程序将自动完成**：
> 1. 将核心 Python 引擎与启动批处理部署至 `~/.ai-cli/`；
> 2. 安装 Hooks 到 `~/.claude/hooks/`；
> 3. 安装 Skills 到 `~/.cc-switch/skills/`；
> 4. 自动配置 Windows 用户环境变量 PATH。

### 2. WSL / Linux 环境安装
在 WSL 终端中运行：
```bash
cd /mnt/d/ai-coding/herdr-toolkit/scripts
chmod +x *.sh
./install.sh
```
> **安装程序将自动完成**：
> 1. 部署核心引擎与 CLI 入口至 `~/.local/bin/`；
> 2. 将全授权透明包装器安全部署到 `/usr/local/bin/`；
> 3. 建立 Codex 与 Claude 的 Skill 软链接。

---

## ⚡ 智能体协同快速上手

作为主控模型（如 Antigravity / Claude / Codex），在需要调度 Worker 时：

### 0. 环境感知与视口通道裁决
```bash
# 场景 A：若主控在 Linux/WSL 本机 shell，直接执行 herdr（严禁误调用 wsl -e）：
herdr workspace list

# 场景 B：仅当主控在 Windows PowerShell 时，通过双端探针锁定前台（支持无 WSL 优雅降级）：
herdr workspace list
# 若安装并启用了 WSL 则探针 WSL；若 WSL 未安装/不可用或报错，绝不作为任务失败，平滑降级仅使用 Windows 原生 herdr
wsl.exe -e bash -ic 'herdr workspace list'
# 锁定为 WSL 时后续命令前置 wsl.exe -e bash -ic "..."；若锁定为 Windows 或 WSL 未安装/不可用则走原生 herdr
```

### 1. 显式开窗或拆分窗格
```bash
# 推荐方式 A：多 Agent 展示、竞技或需用户查验时，创建独立显式标签页（顶部标签可见）
herdr tab create --workspace <workspace_id> --label "cxd" --cwd "$PWD"

# 方式 B：轻量同屏协助，拆分窗格
herdr pane split --current --direction right --cwd "$PWD" --no-focus
```

### 2. 全授权启动 Worker（根据任务挑选最佳 CLI）
```bash
# 代码主力（全授权 + 全沙箱放行）
herdr pane run <pane_id> "cxd"

# 业务全栈交付（全流程免权限拦截）
herdr pane run <pane_id> "cby"

# 架构评审 / 快速检索
herdr pane run <pane_id> "cmy"

# Gemini 3.8 Flash 高频推理
herdr pane run <pane_id> "agy"
```

### 3. 投递任务并挂接看门狗
```bash
# 投递纯净业务任务
herdr agent prompt <worker_name> "请重构订单模块，完成后直接提交。" --wait --timeout 60000

# 挂载看门狗守护并退出当前对话轮次
herdr-watch --coordinator "main" --worker "<worker_name>" --worktree "$PWD" --daemon
```

---

## 主控失效接替（herdr-failover）

新增独立后台守护：有未完成任务时，检测主控额度耗尽或持续 429/503 通道阻断，按可升级的候选配置选择备用主控。默认顺序为 Codex `gpt-6.1-sol/high` → CodeBuddy `deepseek-v4-pro/high` → Pi `claude-opus-4-6-thinking/high` → Agy `gemini-3.8-flash/high`；排除原主控 CLI，避免自接替。

默认仅诊断（dry-run），**安装 Skill 不会自动启动监听**。实际接管需显式 `--execute`、登记未完成任务并绑定原主控模型/provider/推理档位。恢复后须完成唯一交接 ACK 和监听转回才通知原主控。

完整说明见 [使用手册](docs/herdr-failover-manual.md)。cc-switch 云同步包包含独立运行脚本、配置模板和手册；其他 Windows 主机仍需安装 Python、Herdr 与对应 CLI，并配置自身凭据。当前验收为 mock 集成与可重定位测试，未声称真实跨 Windows 主机自动接管已实测。

## 模型额度与任务路由（herdr-quota）

`herdr-quota` 按任务难度、能力、工具和权限筛选模型，再结合冷却、优先级和权重分配任务。中转模型可以在余额未知时参与路由。同优先级下，有已知余量且快刷新的候选优先。Windows 和 WSL/Linux 可通过现有安装脚本安装。

运行 `bin/herdr-quota web` 可打开本地配置服务，在浏览器中编辑模型和试算派发。 [配置步骤](docs/herdr-quota.md#在浏览器里配置)

```bash
herdr-quota status
herdr-quota diagnose
herdr-quota rank --task implement
herdr-quota route --dry-run --task implement --difficulty standard --task-id issue-42 --require-tool git
herdr-watch start --coordinator "$HERDR_PANE_ID" --worker worker-1 --quota-model agy:gemini-4-hydrogen-medium@medium --daemon
```

将 [配置模板](core/quota_config.template.json) 复制到 `~/.ai-cli/quota_config.json` 后可调整模型分工和额度池。命令会读取本机额度记录，Watch 可把绑定模型的限流和探活结果写入同一状态库。 [使用说明](docs/herdr-quota.md)

## 🗑️ 卸载

### Windows 卸载
```powershell
.\scripts\uninstall.ps1
```

### WSL 卸载
```bash
./scripts/uninstall.sh
```

---

## 📄 开源协议
本项目采用 [MIT License](LICENSE)。
