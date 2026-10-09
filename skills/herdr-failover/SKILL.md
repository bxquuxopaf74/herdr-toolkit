---
name: herdr-failover
description: "主控 Coordinator 额度耗尽时自动拉起候选备用 CLI 接替主控角色，并在原主控恢复后自动交还。Use when the user says '主控失效', '额度耗尽接替', 'failover', '备用主控', 'coordinator quota exhausted', or when the coordinator CLI hits quota-exhausted and stops working."
---

# Herdr Failover — 主控失效自动接替与交还（安全加固版）

## 核心纪律（必须遵守）

1. **默认不实际接管（dry-run）**：`herdr-failover start` 默认仅诊断，不真正拉起候选 CLI。只有显式 `--execute` 才启用实际接管。
2. **仅额度耗尽才切换**：只有「额度耗尽（quota exhausted）」才立即触发；429 短限流、503 临时故障仅在「持续故障确证通道阻断」（新事件 + 持续 `--service-fault-window` 秒 + `--service-fault-probes` 次失败探针 + 有已登记任务）时才触发，单次 503 短波动不触发。
3. **仅已登记任务才切换**：存在已登记未完成任务/待处理消息才切换；历史错误（首次基线 + 事件指纹去重）不重复触发。
4. **候选 CLI 可配置（版本化 schema）**，默认顺序（model ID 与 high 档位经本机 CLI 帮助确认）：
   - `codex` — `gpt-6.1-sol`（reasoning=high，`-c model_reasoning_effort="high"`）
   - `cby` — `deepseek-v4-pro`（`--effort high`）
   - `pi` — `claude-opus-4-6-thinking`（provider 跨主机可配置，`--thinking high`）
   - `agy` — `gemini-3.8-flash`（`--effort high`）
   - 未知 cli/model/档位一律 blocked，不静默降级；探活与启动使用同一 model/档位参数。
   - 候选选择排除原主控自身（防自己接替自己），失败后顺序降级。
5. **交还闭环**：原主控额度恢复（连续 2 次 nonce 探活成功）后，必须等候选主控「停止派发 + 写唯一 epoch 交接文件 ACK」且 pane 真实 idle 才向原主控发送恢复通知（校验送达成功）；超时绝不唤醒原主控。
6. **零 Token 守护**：注入 Prompt 走 `herdr pane send-text` + `send-keys enter`。

---

## 候选配置（版本化 schema）

候选含稳定字段：`id` / `cli` / `model` / `provider` / `reasoning` / `enabled` / `order`。

- 默认模板：`skills/herdr-failover/scripts/failover_config.template.json`（随 Skill 分发）。
- 本机用户配置：`~/.ai-cli/failover_config.json`（与模板分离，可编辑快速升级；不写凭据）。
- 查看/校验：
  ```bash
  herdr-failover config show      # 查看生效候选 + 映射结果（OK/BLOCKED）
  herdr-failover config validate  # 校验本机用户配置
  ```
- 配置在 monitoring 安全点重载并记录版本；运行中的候选绑定快照不被改动，交还中不热切换。

---

## 状态机

```
MONITORING → COORDINATOR_DOWN → FAILOVER_ACTIVE → RECOVERY_DETECTED → HANDBACK → EXIT
```

| 状态 | 含义 | 关键动作 |
| --- | --- | --- |
| MONITORING | 定时（默认 45s）读取主控终端输出 | 分类 429/503/额度耗尽；首次基线去历史错误；安全点重载配置 |
| COORDINATOR_DOWN | 二次确认（等 30s） | 收集 worker、脱敏切片、未完成任务 |
| FAILOVER_ACTIVE | 按配置顺序选择候选 | 排除原主控自身 + 顺序降级；新 Tab 绑定原 workspace/cwd；未就绪/注入失败不算接管 |
| RECOVERY_DETECTED | 定时（默认 300s）nonce 探活原主控 | 连续 2 次成功（间隔 30s）才确认恢复 |
| HANDBACK | 通知候选停止派发 + 写唯一 epoch 交接文件 | 严格校验 ACK + pane 真实 idle；超时不唤醒原主控 |
| EXIT | 交还完成（ACK + 送达 + watch 转回） | 守护退出 |

---

## 标准操作流程（SOP）

### 第 0 步：防重入检查
```bash
herdr-failover ps
```

### 第 1 步：登记未完成任务（仅登记后才切换）
```bash
herdr-failover register-task --group "<group>" "<task_id>" --worker "<worker>" --description "<描述>"
# 完成/取消后注销
herdr-failover deregister-task --group "<group>" "<task_id>"
```

> 完整安装 / cc-switch 跨机 / 候选配置升级 / 持续故障策略 / 手动交接恢复，见 `references/manual.md`。

### 第 2 步：先 dry-run 诊断（安全默认）
```bash
herdr-failover start --coordinator "$HERDR_PANE_ID" --group "<group>" --daemon
```

### 第 3 步：确认无误后启用实际接管
```bash
# 显式注册原主控 provider/model（用于额度恢复探活，不注册则恢复探活 fail closed）
herdr-failover start --coordinator "$HERDR_PANE_ID" --group "<group>" \
  --coordinator-cli-type codex --coordinator-model gpt-6.1-sol \
  --execute --daemon
```

### 第 4 步：查看状态与日志
```bash
herdr-failover ps / manifest / logs -f / stop [pane_id] / config show
```

---

## 跨 Windows 主机使用（cc-switch 云同步）

运行时与 `herdr_watch` 依赖 + 配置模板随 Skill 打包在 `skills/herdr-failover/scripts/` 下，**不依赖**本机仓库 `core/`、固定 `C:\Users\20636`、`/home/ubuntu`、Y 盘或本机 PATH 包装器。

Windows 通过本机 `python` / `py` 启动：
```powershell
cd <cc-switch-skills>\herdr-failover\scripts
.\herdr-failover.cmd --help
.\herdr-failover.cmd config show
.\herdr-failover.cmd start --coordinator <pane_id> --group <group> --execute
```

**先决条件**（cc-switch 仅负责 Skill 分发，不保证安装以下依赖）：
- Python 3.9+、Herdr CLI 可连通、候选 CLI 已安装且凭据有效。
- 远端主机缺依赖时启动器安全提示并退出，绝不声称可直接运行。

单源一致性：改运行时只改 `core/`，运行 `python3 scripts/package_failover.py` 生成/校验 skills 副本；同步包不含私钥/token/session 原文或本机 state/log。

---

## 配合 herdr-watch 使用示例
```bash
herdr-failover register-task --group "$GROUP" "task-1" --worker "agy1"
herdr-failover start --coordinator "$HERDR_PANE_ID" --group "$GROUP" --execute --daemon
herdr-watch --coordinator "$HERDR_PANE_ID" --worker "agy1" --mode status --daemon
```

---

## 故障排查与自愈

1. **候选全部不可用/blocked**：`config show` 查看映射结果；确认 CLI 已安装且 model/档位在真实支持范围内。
2. **未触发切换**：确认已 `register-task`、事件为额度耗尽（非 429/503）、非历史重复错误。
3. **交还超时**：候选未 ACK 时不唤醒原主控（防双主控），查 `herdr-failover ps` 的 `handback_failed` 与日志。
4. **注入失败/未就绪**：不算接管，自动回退监控。
