# Herdr Failover 使用手册

> 主控 Coordinator 额度耗尽/通道阻断时自动拉起候选备用 CLI 接替，并在原主控恢复后自动交还。

---

## 1. 安装

### 1.1 Windows / WSL 一键安装

```bash
# WSL / Linux
cd herdr-toolkit/scripts && chmod +x *.sh && ./install.sh

# Windows PowerShell
cd herdr-toolkit\scripts && .\install.ps1
```

安装脚本会：
- 部署核心引擎 `herdr_failover.py`（+ `herdr_watch.py`）到 `~/.ai-cli/tools/`；
- 安装 CLI 入口 `herdr-failover`（`~/.local/bin/` 或 `~/.ai-cli/bin/`）；
- 生成可重定位运行时副本到 `skills/herdr-failover/scripts/`（单源一致性，运行 `scripts/package_failover.py`）；
- 链接 Skill 到 Codex/Claude 环境。

### 1.2 卸载

```bash
# WSL
./scripts/uninstall.sh
# Windows
.\scripts\uninstall.ps1
```

> 注意：安装脚本只追加 herdr-failover 相关条目，**不覆盖**既有的 `herdr-watch` 入口。若本机 `herdr-watch` 因 `C:/Users/20636` 之类的历史硬编码回退路径报错，属历史遗留问题，与本功能无关，需单独排查（见「部署说明」）。

---

## 2. cc-switch 跨机云同步先决条件

`cc-switch` 仅负责分发 Skill 目录（含随包的运行时、`herdr_watch` 依赖、配置模板、启动器）。**它不负责安装 Python / Herdr / CLI / 凭据**。

其他主机要直接使用本 Skill，必须自行满足：
- Python 3.9+（`py -3` / `python` / `python3` 之一可用）；
- Herdr CLI 可连通（`herdr workspace list` 返回 0）；
- 候选 CLI（codex/cby/pi/agy）已安装且凭据有效；
- 本机用户配置 `~/.ai-cli/failover_config.json`（可选，缺省用默认模板）。

缺少上述依赖时，随包启动器会安全提示并退出，**不会声称可直接运行**。

### 随包相对入口（不依赖固定路径）

```powershell
# Windows：进入云同步后的 Skill 目录
cd <cc-switch-skills>\herdr-failover\scripts
.\herdr-failover.cmd --help
.\herdr-failover.cmd config show
.\herdr-quota.cmd route --dry-run --task implement --difficulty standard
```

```bash
# WSL / Linux
cd <skills>/herdr-failover/scripts
./herdr-failover --help
./herdr-quota route --dry-run --task implement --difficulty standard
```

启动器通过 `%~dp0` / `BASH_SOURCE` 自定位，**不依赖** `C:\Users\20636`、`/home/ubuntu`、Y 盘或本机 PATH 包装器。

---

## 3. 任务登记与注销

failover 仅在存在「已登记未完成任务 / 待处理消息」时才会触发切换。登记后任务完成/取消需**注销**，避免误触发。

```bash
# 登记任务
herdr-failover register-task --group "<group>" "<task_id>" --worker "<worker>" --description "<描述>"

# 完成/取消后注销
herdr-failover deregister-task --group "<group>" "<task_id>"

# 查看 failover 眼中的已登记任务
herdr-failover manifest [--group <group>]
```

---

## 4. 启动守护（dry-run / execute）

```bash
# 1) 先 dry-run 诊断（安全默认，不实际拉起候选）
herdr-failover start --coordinator "$HERDR_PANE_ID" --group "<group>" --daemon

# 2) 确认后启用实际接管（并显式注册原主控 provider/model/reasoning 用于恢复探活）
herdr-failover start --coordinator "$HERDR_PANE_ID" --group "<group>" \
  --coordinator-cli-type codex --coordinator-model gpt-6.1-sol \
  --coordinator-provider custom --coordinator-reasoning high \
  --execute --daemon
```

**常用 Codex 主控实例**（本机 `~/.codex/config.toml` 确认 `model_provider=custom`、`model=gpt-6.1-sol`）：

```bash
herdr-failover start --coordinator "$HERDR_PANE_ID" \
  --coordinator-cli-type codex --coordinator-model gpt-6.1-sol \
  --coordinator-provider custom --coordinator-reasoning high \
  --execute --daemon
```

### 自动监听 ≠ 安装 Skill 自动常驻

安装 Skill **不会**自动常驻后台守护。必须在每次需要时显式执行 `herdr-failover start ... --daemon` 才会开始监听；`stop` 或进程退出即停止监听。

---

## 5. 候选配置（版本化 schema 与 Quota 路由兼容）

候选字段：`id/aliases/cli/model/provider/reasoning/enabled/order/deprecated/replaced_by/quota_profile`。默认顺序（Agy 带档位模型名不传 `--effort`）：

| 顺序 | id | cli | model | reasoning | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | codex | codex | gpt-6.2-sol | high | OpenAI 官方模型；本地服务商可用性暂定 |
| 2 | agy | agy | gemini-4-carbon-high | high | Agy 带档位模型名（不传 `--effort`） |
| 3 | agy-neon | agy | gemini-4-neon-high | high | Agy 带档位模型名（不传 `--effort`） |
| 4 | cby | codebuddy | deepseek-v4-pro | high | DeepSeek-V4-Pro-0813 官方支持 |
| 5 | pi | pi | claude-opus-4-6-thinking | high | Pi 兼容兜底 |

```bash
herdr-failover config show        # 查看生效候选 + quota 状态 + 映射（OK/BLOCKED/DEPRECATED）
herdr-failover config validate    # 校验本机用户配置
herdr-failover start --coordinator "$HERDR_PANE_ID" --selection-policy quota --execute --daemon
```

- 默认模板：`skills/herdr-failover/scripts/failover_config.template.json`（随包分发）。
- 本机用户配置：`~/.ai-cli/failover_config.json`（与模板分离，可编辑快速升级；**不写凭据**；保留旧 schema 与手动 `order` 兼容）。
- **升级**：编辑用户配置后，守护在 monitoring 安全点自动重载并记录 `schema_version`；运行中的候选绑定快照不被改动，交还中不热切换。
- 未知 cli / model / 档位或 Agy 带档位矛盾一律 `BLOCKED`，不静默降级；候选选择排除原主控自身、已下线模型与已知冷却/耗尽模型，失败后顺序降级。

---

## 6. 故障判定策略

- **额度耗尽（quota exhausted）**：有新事件（首次基线去历史错误 + 事件指纹去重）+ 已登记任务 → 立即进入二次确认接管。
- **429 短限流 / 503 临时故障**：默认**不**触发。仅当持续故障确证「通道阻断」才接管：
  - 仅新事件；
  - 至少持续 `--service-fault-window`（默认 600s）**且** `--service-fault-probes`（默认 3 次）次失败探针；
  - 有已登记任务；
  - 区分短波动：单次 503 不触发。
- 没有已登记任务 → 永不切换。

```bash
herdr-failover start ... --service-fault-window 600 --service-fault-probes 3 --execute
```

---

## 7. 查看 / 停止 / 手动交接

```bash
herdr-failover ps                    # 状态看板
herdr-failover ps --json
herdr-failover logs -f               # 实时日志
herdr-failover stop [pane_id]        # 停止（仅杀自身守护 PID，绝不杀无关进程）
```

### 手动安全交接失败恢复

若交还失败（`handback_failed`，未获候选 ACK，**未唤醒原主控**）：
1. `herdr-failover ps` 确认状态与 `handoff` 交接文件路径；
2. 人工确认候选主控已停止派发、进度已落盘；
3. 手动将进度摘要写入唯一 epoch 交接文件（`~/.ai-cli/state/failover/handoff/<group>.<epoch>.handoff.json`），字段含 `epoch/backup_pane/original_session/stopped_dispatch:true/summary`；
4. 或直接 `herdr-failover stop` 后重新启动。

---

## 8. 测试边界说明

本仓库的集成测试为 **unittest + mock**（mock `subprocess`/Herdr 调用），验证状态机、探活 fail-closed、交还 ACK、配置校验、候选选择等逻辑；**不包含真实 Windows 实测**。Windows 入口与路径逻辑（`%~dp0` 自定位、`py -3` 探测、argv 引号处理）通过静态断言与跨平台路径单测覆盖，真实 Windows 部署需在目标机验证先决条件。
