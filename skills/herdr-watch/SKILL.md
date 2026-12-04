---
name: herdr-watch
description: "Delegate long-running tasks to another Herdr Agent and wait for completion with zero Token polling. Use when dispatching work to a worker agent (e.g. agy1, codex, claude) and the task will take more than a few minutes. Also use when the user says '委派', '派发任务', '后台监听', '等他做完通知我', 'watch agent', 'delegate task', or when you would otherwise loop on herdr agent get."
---

# Herdr Watchdog — 异步委派与零 Token 静默挂起

## 核心纪律（必须遵守）

当你作为主控（Coordinator）将耗时任务委派给另一个 Agent（Worker）时，**严禁使用 while 循环、sleep 或反复执行 `herdr agent get` 轮询状态**。每一次轮询都消耗大模型推理 Token，长时间等待会浪费数万至数十万 Token 并膨胀上下文窗口。

正确做法是启动后台看门狗守护进程 `herdr-watch`，然后**立即结束当前对话回合**，让看门狗在任务完成后通过 `herdr agent prompt` 自动唤醒你。

---

## 标准操作流程（SOP）

### 第 0 步：防重入检查（关键！防互锁与重复监听）

在启动新任务或委派前，**先检查当前系统是否已有针对该 Worker 的活跃看门狗**：

```bash
herdr-watch ps
```

- 若发现目标 Worker **已有活跃任务**：
  - 检查其状态、已运行时长与监工 Coordinator；
  - **不要重复拉起**！若当前 Session 需要接手该任务的完成通知，执行接管命令：
    ```bash
    herdr-watch takeover <worker_name> -c "<your_agent_name_or_id>"
    ```
- 若没有冲突，则正常进行下一步。

### 第 1 步：派发 Worker 任务

```bash
herdr agent prompt <worker_name> "<详细任务提示词>" --wait --until working --timeout 30000
```

> ⚠️ **提示词纪律（严禁污染 Prompt）**：
> 任务提示词仅聚焦业务目标、事实上下文与交付验收要求。**严禁将 CLI 启动参数（如 `--dangerously-skip-permissions`、`--dangerously-bypass-approvals-and-sandbox`、`--yolo`）拼入 Prompt 文本！**
> 免审核参数是 Shell 进程启动命令行参数，仅在终端创建/拉起 Worker 时生效；写入 Prompt 对已在运行的 CLI 毫无作用，且会浪费 Token 并干扰模型判断。

### 第 2 步：记录当前基线（仅 Git 交付模式需要）

```bash
# 获取 Worker Worktree 当前 HEAD 作为基线
git -C "<worker_worktree_path>" rev-parse HEAD
```

必须使用上述 Git 命令的实际输出，不要从 Agent 自述文本复制 SHA。看门狗会在启动时校验并规范化 `base_commit`；无效 SHA 或运行中的 `rev-list` 错误必须立即通知主控并终止，不能静默显示为 `ahead: +0`。

### 第 3 步：启动后台看门狗（支持自动推断分组与日志隔离）

根据任务类型选择合适的模式（推荐加上 `--group` 或由工具自动从 Herdr Session/工程目录推断）：

> ⚠️ **监工 Coordinator 寻址纪律（必须使用唯一 `pane_id`）**：
> - 必须传入具体的唯一 `pane_id`（如 WSL/Linux: `"$HERDR_PANE_ID"`，Windows PowerShell: `"$env:HERDR_PANE_ID"`，或固定窗格 `w0:p8`）或唯一 Agent Name。
> - **严禁使用 `codex`、`claude`、`agy` 等通用 CLI 类型名**：同机经常存在多个同类 CLI 并发（如多个 codex 窗口），通用类型名无法匹配具体的 Agent 实体，且会在多实例下产生歧义，导致 Herdr 报 `agent_not_found` 并彻底丢失唤醒通知！

**代码开发任务（Git 交付模式）** — 要求 Worker 有新 Commit 且工作区干净：

Windows PowerShell：
```powershell
herdr-watch --coordinator "$env:HERDR_PANE_ID" --worker "<worker_name>" --worktree "<worker_worktree_path>" --base-commit "<base_commit_hash>" --daemon
```

Git 判定始终在 `--worktree` 中计算 `base_commit..latest_head`；`--repo` 仅用于项目分组和元数据。主仓库与 Worker worktree 指向不同分支时，不得用主仓库的 `HEAD` 判断 Worker 是否产生提交。

WSL / Linux：
```bash
herdr-watch --coordinator "$HERDR_PANE_ID" --worker "<worker_name>" --worktree "<worker_worktree_path>" --base-commit "<base_commit_hash>" --daemon
```

**非代码产出任务（状态模式）** — Worker 变为 idle/done 即通知：

Windows PowerShell：
```powershell
herdr-watch --coordinator "$env:HERDR_PANE_ID" --worker "<worker_name>" --mode status --daemon
```

WSL / Linux：
```bash
herdr-watch --coordinator "$HERDR_PANE_ID" --worker "<worker_name>" --mode status --daemon
```

**部署、数据处理等需要区分成功/失败的任务（双标志模式）**：

Windows PowerShell：
```powershell
herdr-watch --coordinator "$env:HERDR_PANE_ID" --worker "<worker_name>" `
  --mode flag `
  --flag-file "<success.flag>" `
  --failure-flag-file "<failure.flag>" `
  --blocked-message "Worker 执行失败，请读取报告处理" `
  --daemon
```

WSL / Linux：
```bash
herdr-watch --coordinator "$HERDR_PANE_ID" --worker "<worker_name>" \
  --mode flag \
  --flag-file "<success.flag>" \
  --failure-flag-file "<failure.flag>" \
  --blocked-message "Worker 执行失败，请读取报告处理" \
  --daemon
```

派发 Prompt 时要求 Worker 在结束时恰好创建一个结果标志：成功创建 `success.flag`，失败或阻塞创建 `failure.flag`。只要求“成功才创建标志、失败只写报告”会导致失败结果无法自动唤醒主控。

> **提示**：未显式传 `--group` 时，工具会自动按 `Herdr Session / Workspace / 工程目录名` 智能推断，并自动将日志隔离在 `~/.ai-cli/logs/watches/<group>/<worker>.log`。

### 第 4 步：立即停止（关键！）

启动看门狗后，你必须：
1. 向用户报告："已委派任务给 `<worker>`，后台看门狗已启动（分组: `<group>`），主控进入静默等待。Worker 完成后会自动唤醒我继续下一阶段。"
2. **立即停止调用任何工具，结束当前回答。**
3. 不要试图"顺便检查一下状态"、不要"等一会儿再看看"。

---

## 实时监控与运维命令（CLI 可视化看板）

人类用户或 Agent 在需要了解当前执行情况时，可随时使用以下命令，**0 Token 消耗**：

| 命令 | 说明 |
| :--- | :--- |
| `herdr-watch ps` (或 `list`) | 查看当前活跃的任务列表（含 `[RUNNING]`、`[COOLING]` 冷却中与 `[IDLE_WARN]` 异常闲置任务）、耗时/倒计时等 |
| `herdr-watch ps -a` | 查看包含历史已完成、已终止的任务全量大盘 |
| `herdr-watch ps -g <group>` | 仅查看指定分组/项目下的看门狗任务 |
| `herdr-watch top` | 终端交互式动态刷新大盘（按 `Ctrl+C` 退出） |
| `herdr-watch logs <worker>` | 查看指定 Worker 的看门狗判定日志（默认输出最后 50 行） |
| `herdr-watch logs <worker> -f` | 实时跟随跟踪日志输出（类似 `tail -f`） |
| `herdr-watch takeover <worker> -c <new_coord>` | 跨 Session 切换通知目标（避免原 Session 关闭导致通知丢失） |
| `herdr-watch stop <worker>` (或 `kill`) | 手动终止指定的看门狗后台进程（如冷却中不想等了随时取消） |
| `herdr-watch clean` | 清理所有已结束、已终止或陈旧的历史任务状态记录 |

---

## 限流冷却管理与长周期死等自愈（方案 2）

当后台 Worker（Codex、Claude、Agy 等）遭遇大模型速率限制（429 Too Many Requests / Resource Exhausted / Weekly Quota Limit）时，可能需要等待数小时甚至十几个小时才能恢复。看门狗提供了完备的**零 Token 冷却死等与全链路可观测机制**：

1. **智能限流特征解析**：
   - 自动检测 Worker 控制台报错信息中的限流特征与配额到期时间；
   - 自动解析绝对时间（如 ISO 时间戳、`2026-09-12 04:00:00`）或相对时长（如 `try again in 5h30m`、`wait 45 minutes`）；
   - 若未声明具体恢复时间，根据模型/CLI 类型自动设置合理的阶梯冷却基线（默认 30 分钟至周限默认）。
2. **零 Token 静默挂起（`COOLING` 状态）**：
   - 进入冷却期后，看门狗停止对 Worker 盲目发送 Prompt，避免在限流期间浪费 Token；
   - 任务状态标记为 `[COOLING]`，后台看门狗进入低频心跳休眠模式。
3. **大盘全景可观测性**：
   - 运行 `herdr-watch ps` 或 `herdr-watch top` 时，冷却中任务醒目标注为 `[COOLING]`；
   - 进度详情区直观显示剩余倒计时与唤醒目标，如：`REMAINING: 09h 42m | TARGET: 2026-09-12 04:00 | 原因: Weekly quota limit reached`；
   - 状态一目了然，无需猜测 Worker 是否卡死。
4. **用户随时干预与取消清理**：
   - **不想等了随时取消**：直接运行 `herdr-watch stop <worker>` 即可安全终止该看门狗监听；
   - **清理看板数据**：运行 `herdr-watch clean` 即可一键清除所有已取消或已完成的历史任务；
   - **停止 Worker**：配合 `herdr agent stop <worker>` 即可彻底释放 Worker 进程。
5. **冷却到期自动唤醒接续与【统一纯净提示词规范】**：
   - 倒计时结束后，看门狗自动解除 `COOLING` 状态；
   - **统一纯净提示词规范（杜绝噪音）**：向原 Worker 窗口仅注入干脆利落的业务指令：
     > `"请继续执行刚才未完成的任务。"`
   - **严禁废话干扰**：绝对不携带 `[Watchdog]`、`换号完成`、`Sub2API`、`冷却结束` 等对模型无意义的提示词，确保模型注意力 100% 聚焦在业务代码上。

---

## 多 CLI 通用额度心跳探针与定时自愈（通用探活模式）

针对 Codex（Sub2API/中转）、Agy (Antigravity)、Cby (CodeBuddy)、Gemini CLI、Pi 等各类客户端，当遇到模型限流（429）、配额耗尽或任务因额度不足停滞时，看门狗内置了**多 CLI 通用旁路心跳探针引擎**：

派发时使用 `herdr-quota` 的模型配置，可以为 Watch 增加 `--quota-model <CLI:provider/model@档位>`。Watch 使用该配置的账号标签、模型和推理档位探活，并将观测写入本机额度库。探活成功后等待 Herdr 确认 Worker 已接单，模糊送达时保留监听，避免重复发送。

1. **保留 Worker 进程与终端 Memory（不杀会话）**：
   - 遇到限流或配额耗尽报错时，不强制杀死 Worker 终端，保留当前会话历史和工具状态；
   - 自动推断客户端类型（`codex` / `agy` / `cby` / `gemini` / `pi` / `claude`），将看门狗标记为 `[PROBING]` 状态。
2. **零污染定时轻量心跳探活**：
   - 默认每 30 分钟（可由 `--probe-interval` 自定义）向目标客户端派发 1 个 Token 的极简命令探针（如 Codex Sub2API 心跳、`agy -p 1`、`cby -p 1`、`gemini -p 1`、`pi -p 1`）；
   - 探活在独立子进程或网络层静默完成，不向原 Worker 会话注入任何垃圾内容；
   - 处于 `[PROBING]` 期间自动冻结任务运行超时计时器，完美支持夜间与周末 48 小时长周期无人值守挂机。
3. **额度恢复毫秒级裁决与纯净唤醒**：
   - 探针一旦执行成功并确认额度恢复，看门狗自动将任务重置为 `[RUNNING]`；
   - 仅向原 Worker 会话注入纯净指令：`"请继续执行上一阶段未完成的工作，严格按既定要求推进，完成后正常交付。"`，实现无感继续干活！

---

## Agy 多账号自动轮换（开关配置，默认关闭）

针对 Antigravity（Agy）CLI 额度有限且各会话共享系统底层凭证的场景，看门狗保留了**全局集群协同切号能力**，但**默认处于关闭状态**（因当前接口无法稳定查询刷新时间，推荐统一使用定时探活自愈）：

1. **开关配置与控制优先级**：
   - **全局配置**：`~/.ai-cli/config.json` 中的 `"enable_agy_switch": false`（默认值）；
   - **环境变量**：`HERDR_ENABLE_AGY_SWITCH=1`（开启）或 `0`（关闭）；
   - **命令行参数**：`herdr-watch start --enable-agy-switch`（显式开启）或 `--no-agy-switch`（显式关闭）；
   - **默认行为**：默认关闭切号，Agy 配额耗尽时直接转入多 CLI 通用探活模式，等待额度恢复后原位唤醒。
2. **若显式开启切号时的协同机制**：
   - 自动扫描本地 Agy 账号池账本（`~/.ai-cli/state/agy_pool_status.json`）；
   - 记录所有并发 Agy Worker 的精确会话 UUID，全局统一退出回 Shell；
   - 切换系统凭据后，使用 UUID 原样精确重新拉起所有 Worker，并注入纯净指令唤醒继续执行。

---

## 无人值守智能自动解卡（Auto-Unblock Engine）

当 Worker 刚拉起或进入全新工作区时，各大 AI CLI（Antigravity、Claude Code、Codex、Pi、Grok、Hermes 等）常会弹出交互式工作区信任或权限确认（如 `Do you trust the contents of this project?`、`Quick safety check: Do you trust... [y/n]`、`Allow tool execution?`）。若无人值守，Worker 将停在确认界面处于 `blocked` 状态，导致主控投递任务死锁。

看门狗内置了**多 CLI 智能自动解卡引擎**（默认开启，零人工干预）：
1. **自动抓取终端**：当 Worker 刚启动或进入 `blocked` 时，自动调用 Herdr 原生快照抓取终端输出。
2. **多 CLI 规则自适应匹配**：
   - **Antigravity / Gemini**：单选高亮菜单自动发送 `enter`；
   - **Claude Code / Codex / Pi / Grok**：中英文 `[y/n]` 确认自动发送 `y` + `enter`；
   - **SSH / Git 连接**：主机可信度 `(yes/no)` 自动发送 `yes` + `enter`；
   - **回车继续提示**：`Press Enter to continue` 自动发送 `enter`。
3. **秒级解开互锁**：自动注入按键后，Worker 状态瞬间恢复为 `idle`，主控 prompt 畅通投递。
4. **防死锁保护**：同一任务最大重试 5 次（可由 `--max-unblocks` 配置），若为复杂未知异常则安全降级并唤醒监工。

---

## 多 Session 防护与并发互锁机制

1. **单 Worker 排他锁（Worker Mutex）**：
   - 同一分组下的同一 Worker 只能被一个活跃的看门狗监听。
   - 若重复拉起，系统会自动拦截并打印详细冲突信息（包括 PID、当前监工、已运行时长），防止多 Session 互相抢占或重复投递。
2. **跨 Session 无缝接管（Takeover）与监工自愈**：
   - 若发起任务的主控 Session 关闭、崩溃或终端重启导致原有 `pane_id` 失效，新 Session 无需杀掉后台看门狗或中断 Worker，只需运行：
     Windows PowerShell：
     ```powershell
     herdr-watch takeover <worker> -c "$env:HERDR_PANE_ID"
     ```
     WSL / Linux：
     ```bash
     herdr-watch takeover <worker> -c "$HERDR_PANE_ID"
     ```
     后台看门狗会自动将目标监工与唯一 `pane_id` 更新为新窗格，在任务完成或阻塞时自动唤醒新 Session。
3. **僵尸任务自动自愈（Stale Auto-Healing）**：
   - 若旧看门狗进程意外异常终止，系统在列表与检测时会自动将残留标记为 `STALE` 并允许重新拉起。

---

## 唯一 pane_id 寻址与通知送达保障

1. **唯一 pane_id 寻址机制（严禁通用 CLI 名称）**：
   - 在多 Agent 或多 Worktree 并发环境中，同机往往运行着多个同种 CLI（如多个 Codex、多个 Claude 等）。若将 `--coordinator` 填为 `codex`，Herdr 的 `agent prompt` 会因无法寻址而报错 `agent_not_found`，导致看门狗判定完成后通知凭空蒸发。
   - 因此，启动看门狗必须传入精确的 `pane_id`（可通过环境变量获取：WSL/Linux 为 `$HERDR_PANE_ID`，Windows PowerShell 为 `$env:HERDR_PANE_ID`；或通过 `herdr pane current` 查询）。看门狗引擎在启动和通知时会自动校验唯一性并拒绝多实例歧义的通用 CLI 名称。
2. **双层唤醒与通知送达保底（送达状态透明化）**：
   - **主通道**：优先通过 Herdr 原生 `agent prompt <target>` 等待进入 working 状态，实现标准对话唤醒；
   - **备用通道（Pane 回退）**：若 Prompt 注入返回非 0 或报错（如 Agent 处于特殊交互界面或非标准命名），看门狗自动回退到 `herdr pane send-text <pane_id>` 并追加 `Enter` 键，物理级唤醒窗格；
   - **状态追踪与看板报警**：若两次尝试均未送达（如 Pane 已被彻底销毁且未及时 takeover），看门狗会准确记录 `notification_status: failed`，在 `herdr-watch ps` 看板中醒目标注 `[通知未送达]`，并记录在日志中，坚决不静默假装成功退出。

---

## 未交付异常闲置告警与核查机制（防无限 RUNNING）

在 `flag` 或 `git` 交付模式下，当 Worker 处于 `idle` 或 `done` 状态且交付条件（新 Commit 且 Clean、或目标标志文件）尚未满足时：
- **历史痛点**：若 Worker 意外中断、未生成 `.ok` / `.fail` 标志或未提交代码，原有看门狗会无限保持 `RUNNING`，主控收不到任何通知；若设置了 `timeout=0` 更会永久静默挂死。
- **异常闲置自动提醒**：若 Worker 持续处于 `idle` 或 `done` 状态超过可配置宽限（`--idle-alert-grace` / `--idle-grace`，默认 300 秒 = 5 分钟）：
  - 看门狗向 Coordinator **单次注入提醒通知**，提示检查 Worker 状态（可能在运行后台任务、发生意外中断或等待交互）；
  - **送达失败有节流重试**：若首次通知因 Coordinator 忙碌或窗格异常返回失败，看门狗绝不盲目假定成功，而是保持单次送达诉求并实施**有节流的重试**（至少 60 秒重试间隔）；一旦成功送达，本次闲置周期内不再重复打扰主控；
  - **继续监听不认定失败**：考虑到测试或后台任务可能导致短暂停顿，告警仅要求主控核查，看门狗**不会自动将任务标记为失败或退出**，继续保持后台监听；
  - **恢复 working 与非闲置重置**：一旦 Worker 重新进入 `working` 状态，异常闲置计数与告警标记自动清零；若出现 `unknown` 或其它非 `idle`/`done` 状态，同样终止本次连续闲置周期，彻底杜绝因间歇状态累加而误报持续闲置；
  - **看板显式可观测性**：`herdr-watch ps` / `top` 看板中，状态列醒目标注为 `[IDLE_WARN]`，详情列显示 `[异常闲置: 持续 XmXs (待核查)]`；若通知尚未送达，前置醒目标注 `[通知未送达]`；
  - **防误报机制**：当任务处于限流冷却（`COOLING`）、心跳探活（`PROBING`）或终端阻断（`blocked`）状态时，不触发闲置告警；
  - **长挂机兼容**：即便指定 `--timeout 0`（无限工时），闲置告警机制仍独立生效。

---

## 日志隔离规范

为了避免多项目、多 Agent 协作时日志混淆，系统默认实施**层级化日志隔离**：
- **存储路径**：`~/.ai-cli/logs/watches/<group>/<worker>.log`
  - Windows: `C:\Users\<username>\.ai-cli\logs\watches\<group>\<worker>.log`
  - WSL: `~/.ai-cli/logs/watches/<group>/<worker>.log`
- 每个 Worker 在专属目录拥有独立日志文件，追加写入，阅读日志时互不干扰。

---

## 参数速查（启动参数）

| 参数 | 必填 | 说明 |
| :--- | :---: | :--- |
| `--coordinator, -c` | ✅ | 监工 Agent 的唯一 Pane ID（如 WSL: `$HERDR_PANE_ID`、PowerShell: `$env:HERDR_PANE_ID`、固定 `w0:p8`）或唯一 Agent Name；严禁使用通用 CLI 类型名（如 `codex`） |
| `--worker, -w` | ✅ | Worker Agent 名称或 ID |
| `--group, -g` | 否 | 所属分组/Session/项目（未填则自动智能推断，用于日志隔离与任务归类） |
| `--mode` | 否 | `auto`（默认，自动推断）/ `git` / `status` / `flag` |
| `--worktree` | 否 | Worker 的 Git Worktree 路径（Git 模式必填） |
| `--base-commit` | 否 | 基线 Commit Hash（未填则自动获取当前 HEAD） |
| `--flag-file` | 否 | 成功标志文件路径，文件更新时判定完成 |
| `--failure-flag-file` | 否 | 失败标志文件路径，文件更新时按失败/阻塞结果通知 |
| `--idle-alert-grace` (别名 `--idle-grace`) | 否 | Worker 处于 `idle`/`done` 且交付未满足时的异常闲置告警宽限秒数（默认 300 秒 = 5 分钟，设为 0 表示禁用） |
| `--idle-alert-message` | 否 | Worker 持续异常闲置时的自定义提醒通知模板 |
| `--daemon, -d` | 否 | **强烈推荐**，后台静默运行并立即返回 |
| `--force` | 否 | 强制覆盖已有同名 Worker 的看门狗进程 |
| `--timeout` | 否 | 最大超时秒数（默认 7200 = 2小时；**传 `0` 表示无限超时**，适合周末/夜间挂机） |
| `--interval` | 否 | 检测间隔秒数（默认 30） |
| `--probe-interval` | 否 | 针对中转限流/额度耗尽的 Sub2API 极简心跳探活周期（秒，默认 1800 秒 = 30分钟） |
| `--no-probe` | 否 | 禁用针对 Codex Sub2API 的自动心跳探针功能 |
| `--log-file` | 否 | 自定义日志文件路径（若未指定，默认按分组自动隔离） |
| `--message, -m` | 否 | 自定义完成通知（支持 `{worker}` `{head}` `{elapsed}` `{group}` `{commit_msg}` 插值） |
| `--blocked-message` | 否 | Worker 阻塞时的自定义报警消息 |
| `--no-auto-unblock` | 否 | 禁用自动解卡功能（默认开启：自动识别各 CLI 的工作区信任与交互确认并自动按键通过） |
| `--max-unblocks` | 否 | 针对同一 Worker 的最大自动解卡尝试次数（默认 5 次，超出后转入人工告警） |
| `--no-auto-rotate` | 否 | 禁用 Agy 账号池自动轮换与限流自愈功能 |
| `--agy-account-pool` | 否 | 自定义 Agy 账号池列表（逗号分隔，如 `b,c,da`，默认自动由 `aga list` 发现） |

---

## 路径兼容性

脚本内置 Windows 与 WSL 双向路径自适应转换：
- 在 PowerShell 中传 `D:\ai-coding\project` 或 `/mnt/d/ai-coding/project` 均可
- 在 WSL 中传 `/mnt/d/ai-coding/project` 或 `D:\ai-coding\project` 均可

---

## 看门狗的完成判定策略

| 模式 | 判定条件 | 适用场景 |
| :--- | :--- | :--- |
| `git` | HEAD 与 base-commit 不同 + 有新提交 + Worktree Clean | 代码开发、功能实现、Bug 修复 |
| `status` | Worker 的 Herdr 状态变为 `idle` 或 `done` | 分析、评审、测试、问答 |
| `flag` | 成功或失败标志文件存在且修改时间晚于启动时间 | 部署、数据处理、自定义流水线、构建产物 |
| `auto` | 根据传入参数自动选择（有 worktree → git，有 flag-file → flag，否则 status） | 默认推荐 |

---

## 被唤醒后的行为

当看门狗通过 `herdr agent prompt` 唤醒你时，你会收到一条包含 Worker 完成信息的消息。此时你应该：
1. 读取 Worker 的产出（`herdr agent read <worker>`、检查 Git log 等）
2. 验收交付物
3. 根据结果决定下一步：继续委派新任务、合并代码、或向用户汇报

---

## 脚本位置

核心 Python 脚本：`~/.ai-cli/tools/herdr_watch.py`（也同步存在于本 Skill 的 `scripts/` 目录）

系统命令入口（已在 PATH 中）：
- Windows：`herdr-watch.cmd`（位于 `~/.ai-cli/bin/`）
- WSL：`herdr-watch`（位于 `~/.ai-cli/bin/`，符号链接到 `~/.local/bin/`）
