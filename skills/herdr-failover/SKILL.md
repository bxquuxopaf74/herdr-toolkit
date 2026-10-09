---
name: herdr-failover
description: "主控 Coordinator 额度耗尽时自动拉起备用 CLI 接替主控角色，并在原主控恢复后自动交还。Use when the user says '主控失效', '额度耗尽接替', 'failover', '备用主控', 'coordinator quota exhausted', or when the coordinator CLI hits 429/503 and stops working."
---

# Herdr Failover — 主控失效自动接替与交还

## 核心纪律（必须遵守）

当你作为主控（Coordinator）因额度耗尽（429/503/quota exhausted）无法继续工作，或在多 Agent 协作中检测到主控终端已因额度耗尽而停止时，**严禁让整个协作体系陷入停摆**。正确做法是启动 `herdr-failover` 后台守护进程，让它在主控失效时自动拉起备用 CLI 接替主控角色，并在原主控额度恢复后自动完成交还。

- **备用 CLI 优先级固定**：`cby`（Deepseek-V4-Pro）→ `pi`（Claude Opus 4.6 Thinking）→ `agy`（Gemini 3.8 Flash）。此优先级不可配置。
- **交还闭环**：原主控额度恢复后（连续 2 次探活成功），failover 会通知备用 CLI 整理进度，并通过 `herdr agent prompt` 向原主控发送交接摘要。
- **零 Token 守护**：failover 通过 `herdr pane send-text` + `herdr pane send-keys enter` 注入 Prompt（兼容不被 `herdr agent` 识别的 cby/pi），全程无需主控反复轮询消耗 Token。

---

## 状态机

```
MONITORING → COORDINATOR_DOWN → FAILOVER_ACTIVE → RECOVERY_DETECTED → HANDBACK → EXIT
```

| 状态 | 含义 | 关键动作 |
| --- | --- | --- |
| MONITORING | 定时（默认 45s）读取主控终端输出 | 用 `detect_rate_limit_or_quota()` 检测 429/503/quota exhausted |
| COORDINATOR_DOWN | 二次确认（等 30s 再检测一次） | 收集 worker 列表、主控最近输出、.done/.blocked 标志 |
| FAILOVER_ACTIVE | 按优先级拉起备用 CLI | 新 Tab 创建、注入交接 Prompt |
| RECOVERY_DETECTED | 定时（默认 300s）probe 原主控 API | 连续 2 次成功（间隔 30s）才确认恢复 |
| HANDBACK | 通知备用 CLI 交还 | 等待备用 CLI idle，向原主控发送恢复通知 |
| EXIT | 交还完成 | 守护退出 |

---

## 标准操作流程（SOP）

### 第 0 步：防重入检查

failover 采用全局互斥锁（`~/.ai-cli/state/herdr_failover.lock`），同一时刻只允许存在一个实例。启动前先检查：

```bash
herdr-failover ps
```

若已存在正在运行的实例，使用 `herdr-failover stop <coordinator_pane_id>` 停止旧实例，或用 `--force` 强制覆盖。

### 第 1 步：启动 failover 守护

指定被监控的主控 `pane_id`（**必须唯一，严禁通用 CLI 名称**）：

WSL / Linux：
```bash
herdr-failover start --coordinator "$HERDR_PANE_ID" --daemon
```

Windows PowerShell：
```powershell
herdr-failover start --coordinator "$env:HERDR_PANE_ID" --daemon
```

可选参数：
- `--group <name>`：分组（默认自动推断，用于日志与状态隔离）
- `--check-interval 45`：检测间隔秒数（默认 45 秒）
- `--probe-interval 300`：额度恢复探活间隔秒数（默认 300 秒 = 5 分钟）

### 第 2 步：查看状态与日志

```bash
herdr-failover ps            # 查看状态看板
herdr-failover ps --json     # JSON 格式输出
herdr-failover logs -f       # 实时跟踪日志
herdr-failover stop          # 停止（可带 coordinator_pane_id 过滤）
```

### 第 3 步：主控静默等待

启动 failover 后，主控即可安全休眠（0 Token 消耗）。当主控失效时，failover 会自动拉起备用 CLI 接替；主控恢复后自动交还。

---

## 如何手动触发 failover

若需要在未检测到额度耗尽时手动触发接替（例如主控需临时下线），直接停止原主控使其终端出现 429/503 错误，或强制停止主控 CLI 进程。failover 守护会在下一个检测周期（默认 45s）内发现主控失效，并完成二次确认与自动接替。

---

## 配合 herdr-watch 使用示例

`herdr-failover` 与 `herdr-watch` 互补：`herdr-watch` 负责监听 Worker 完成并唤醒主控，`herdr-failover` 负责主控失效时接替主控角色。

典型的多 Agent 协作场景：

```bash
# 1. 主控启动时，同时挂一个 failover 守护监控自身
herdr-failover start --coordinator "$HERDR_PANE_ID" --daemon

# 2. 主控委派任务给 Worker，并挂 watch 监听 Worker 完成
herdr-watch --coordinator "$HERDR_PANE_ID" --worker "agy1" --mode status --daemon
```

若主控在任务中途额度耗尽：
1. `herdr-failover` 检测到主控失效（429/503/quota），二次确认后拉起备用 CLI（cby/pi/agy）；
2. 备用 CLI 接收交接 Prompt（含 worker 列表、主控最后状态、待办事项），接替主控继续分配任务；
3. 原主控额度恢复后，failover 通知备用 CLI 通过 `herdr agent prompt` 向原主控发送进度摘要，完成交还。

---

## 故障排查与自愈

1. **备用 CLI 全部不可用**：failover 会在每个 probe 周期重试选择备用 CLI，直到任一 CLI 探活通过。检查 `cby -p "1"`、`pi -p --no-tools "1"`、`agy -p "1" --dangerously-skip-permissions` 能否正常返回。
2. **交接 Prompt 未生效**：failover 使用 `herdr pane send-text` + `send-keys enter` 注入（而非 `agent prompt`），请确认新 Tab 的 pane_id 正确且 CLI 已进入交互就绪状态。
3. **交还失败**：若备用 CLI 迟迟未变 idle，failover 最多等待 300s 后仍会向原主控发送恢复通知，保证交还闭环不中断。
4. **原主控额度恢复误判**：恢复探活要求连续 2 次成功（间隔 30s）才确认，避免单次网络抖动导致误交还。
