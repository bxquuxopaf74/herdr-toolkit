# Herdr 模型额度与派发

`herdr-quota` 随 Herdr Toolkit 安装。也可以从仓库直接运行 `bin/herdr-quota`（WSL/Linux）或 `bin\herdr-quota.cmd`（Windows）；cc-switch 同步后的 Skill 包中也可直接运行 `skills/herdr-failover/scripts/herdr-quota`（或 `.cmd`）。

## 默认模型策略与依据

在余额未知时，`quota_config.template.json` 采用如下默认分层策略：

- **轻量对话 / 日历 / 简单阅读与小改（`light`）**：默认优先 **`agy:gemini-4-hydrogen-low`**（`priority=10, weight=8`）。用户已确认 Gemini 4 Hydrogen 额度充足；Google 官方文档确认 `gemini-4-hydrogen` 支持 `low` / `medium` / `high` / `xhigh`，其中 `low` 为最低延迟和最少思考 token 档位；本机 `agy models` 确认真实模型名为 `gemini-4-hydrogen-low`，且 Agy 带档位模型名不传 `--effort`。
- **轻量快恢复候选**：允许 **`cby:deepseek-v4.1-flash@low`**（`priority=10, weight=2`），权重低于 Hydrogen。DeepSeek 官方文档确认 `DeepSeek-V4.1-Flash-1017` 为高并发（2500 并发）、低成本轻量架构（DeepSWE v1.1: 77.0、Terminal-Bench 4.0: 42.3、NL2Repo-Bench: 68.2），且 `codebuddy --help` 确认支持 `deepseek-v4.1-flash` 与 `--effort low`。其能力显式限制为 `1`，不会抢占 `standard` 任务；当 Hydrogen-low 冷却或不可用时可立即顶替轻量任务。
- **简单文档 / 普通功能与日常 Bug 修复（`standard`）**：默认 **`agy:gemini-4-hydrogen-medium`**（`priority=20, weight=8`）。Google 官方文档定位 `medium` 适合交互式编码与响应式文档/工具调用；能力定为 `2`，不承接 `complex` 任务。
- **复杂工程 / 架构 / 深度排障（`complex`）**：优先留给稀缺高能模型（其他模型按少量近似配额管理，由能力门槛、优先级/权重、冷却/恢复证据和可用性共同决定）：
  1. `cxd:gpt-6.2-sol@high`（`priority=30, weight=3`, `pool=codex-local` 复杂任务预留 20%）：OpenAI 官方文档确认 `gpt-6.2-sol` 为编码与多步代理模型（替代 `gpt-5.6-sol`）；**暂定策略**：官方模型页未给出横向数值对比表，且本机 Codex 服务商实际可用性视本机登录/中转而定。
  2. `agy:gemini-4-carbon-high`（`priority=32, weight=2`）：Google 官方定位最强推理模型（复杂软件工程、数学科学、长周期验证）；**暂定策略**：跨族横向比较未见统一公开基准表。
  3. `agy:gemini-4-neon-high`（`priority=34, weight=2`）：Google 官方定位快速前沿复杂工程模型；**暂定策略**：跨族横向比较未见统一公开基准表。
  4. `cby:deepseek-v4-pro@high`（`priority=36, weight=1`）：DeepSeek 官方确认 `DeepSeek-V4-Pro-0813` 支持 `high` 档位及公开发布基准（Terminal Bench 2.1: 87.9、Toolathlon-Verified: 74.1、DSBench-FullStack: 71.1），`codebuddy --help` 确认原生支持。

## 在浏览器里配置

```bash
cd ~/workspace/ai-coding/herdr-toolkit
bin/herdr-quota web
```

在浏览器打开终端显示的地址，默认是 [http://127.0.0.1:8765](http://127.0.0.1:8765)。安装后也可以直接运行 `herdr-quota web`。Windows 从仓库启动可用 `.\bin\herdr-quota.cmd web`。

1. 点 **添加模型**，选择 CLI，填写实际模型 ID。比如 Agy 使用 `agy models` 中的真实带档位名称（如 `gemini-4-hydrogen-medium`），无需重复传 `--effort`；Pi 选择 `pi`，模型填 `glm-5.2`，服务商填 `bailian`。
2. 查看 **任务能力**。默认使用内置分档。需要调整时，开启 **手动定档**。在 **派发偏好** 填优先级和权重，例如两个同优先级模型分别填权重 `8` 和 `2`。
3. 在 **派发预演** 选择任务类型和难度。填任务编号后可试算加权选模。点 **保存配置** 将页面修改写入 `~/.ai-cli/quota_config.json`，第一次保存会创建该文件。

页面默认监听本机，可按 Ctrl+C 停止服务。局域网访问时，可通过 `bin/herdr-quota web --bind 192.168.2.96` 监听指定网卡地址，再打开该地址的 8765 端口。能连到该地址的设备可以读写配置。要编辑另一份配置，可在 `web` 前加 `--config /path/to/quota_config.json`。

## 配置模型与升级诊断

将 [配置模板](../core/quota_config.template.json) 复制到 `~/.ai-cli/quota_config.json`。工具也可以直接读取安装包自带的模板。

- 模型可直接用 `agy:gemini-4-hydrogen-medium`、`cby:deepseek-v4-pro@high` 或 `pi:bailian/glm-5.2` 引用；若同一模型配置了多个推理档位，加 `@high` 等后缀。已有配置的 `id` 和 `aliases` 可继续作为稳定别名。
- 后续模型升级/替换时，可新增新条目，并将旧条目设为 `"deprecated": true`、` "replaced_by": "<新ID>"`（保留向后兼容与诊断提示，不会被 `route` 选中）。
- 运行 `herdr-quota diagnose` 可逐项诊断无效配置（如 Agy 带档位模型与冲突 `reasoning`）、已下线模型、或本机未安装 CLI。
- `tools` 和 `permissions` 描述候选已具备的工具和允许访问的范围。主控可在路由时添加多个 `--require-tool` 和 `--require-permission`。
- `priority` 数值越小越优先；`weight` 为同优先级内的任务分配权重（默认 1）。已知冷却或耗尽的模型跳过，近期探活失败的模型优先级低于其他可用候选，未知余额不虚构数值。

```bash
herdr-quota rank --task implement
herdr-quota rank --task review --catalog
herdr-quota status agy:gemini-4-hydrogen-low
herdr-quota diagnose
```

## 查看额度与可选录入

中转服务可直接派发，由绑定模型的 Watch 自动记录限流。有可用数据时再查询或录入余额。探活在隔离临时目录执行，无工具或仅只读沙箱，不访问用户工作区或数据。

```bash
herdr-quota status
herdr-quota refresh cxd:gpt-6.2-sol
herdr-quota record cby:deepseek-v4-pro --scope model --window weekly --remaining-percent 28
herdr-quota record cby:deepseek-v4-pro --scope model --cooldown-seconds 900
herdr-quota probe cby:deepseek-v4.1-flash
```

本机状态库默认位于 `~/.ai-cli/state/herdr_quota.sqlite3`，保存额度、冷却和探活结果。状态输出中的时间戳按 Unix 秒表示。

## 派发到 Herdr 与 Failover 协同

```bash
herdr-quota route --dry-run --task implement --difficulty standard --task-id issue-42 --require-tool git
```

输出包含选中的 `selected`（含 `reason` 选型理由）、`rationale`、排序后的其他候选，以及各候选的排除原因。已有主控可直接读取 `selected.argv` 启动 Worker，传入 `selected.watch_args` 绑定 Watch。

```bash
herdr-watch start --coordinator "$HERDR_PANE_ID" --worker worker-1 --quota-model agy:gemini-4-hydrogen-medium@medium --daemon
```

`herdr-failover` 也支持保留手动 `order` 兼容或显式启用 `--selection-policy quota`（按能力门槛、冷却状态与额度优先路由备用主控），并仅在存在已登记未完成任务时切换。
