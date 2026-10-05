# Herdr 常见问题排查与自愈手册

本文档归纳了在多 Agent 协同与 Herdr 交互过程中常见的异常场景、底层原因及标准修复手段。

---

## 1. Socket 通信失败：PermissionDenied (OS Error 1)

### 现象
Codex 在执行 `herdr tab list` 或其他 API 交互时，报如下错误：
```
Error: Os { code: 1, kind: PermissionDenied, message: "Operation not permitted" }
```

### 根因
Codex 默认开启了 `codex-linux-sandbox`，该沙箱采用 Linux Namespaces / Landlock 技术，严格限制对 `/home/ubuntu/.config/herdr/herdr.sock` 这一外部 Unix Domain Socket 的访问。

### 解决办法
1. 确保以 `cxd` 启动（包含了 `--dangerously-bypass-approvals-and-sandbox`）；
2. 确保 `~/.codex/config.toml` 中配置了：
   ```toml
   approval_policy = "never"
   sandbox_mode = "danger-full-access"
   ```
3. 底层包装器 `/usr/local/bin/codex` 已强制注入全权限沙箱访问。

---

## 2. Agy 无法获取 API Key 或报错 400/401

### 现象
在 WSL 终端中启动 `agy`，报错提示 `GEMINI_API_KEY is not set` 或无法读取 Windows 宿主机配置。

### 根因
Agy 核心可执行文件为 Windows 版本的 `agy.exe`。当在 WSL 中调用它时，WSL 默认不会将 Linux 环境变量同步至 Windows 环境，除非显式配置 `WSLENV`。

### 解决办法
底层包装器 `/usr/local/bin/agy` 已内置自动桥接机制：
```bash
export WSLENV="GEMINI_API_KEY/w:GOOGLE_GEMINI_BASE_URL/w:${WSLENV}"
```
同时对于 Linux 原生路径，会自动使用 `wslpath -w` 转换为 Windows 格式并以 `--add-dir` 挂载，彻底打通跨环境调用。

---

## 3. Worker 报告 429 Too Many Requests（模型限流）

### 现象
大模型 API 遇到服务商限流，界面提示 429。传统自动化脚本会直接崩毁或不断盲目重试导致封禁。

### 根因与自愈
Herdr 看门狗 `herdr_watch.py` 内部实现了针对各主流模型（Claude、Codex、Gemini、GLM）的自愈引擎：
1. **冷却机制**：自动将任务状态转为 `[COOLING]`，默认休眠等待 60-120 秒；
2. **轻量探针**：利用 `[PROBING]` 状态发送轻量探活请求，确认 API 恢复后再原位唤醒 Worker，无需人工干预。

---

## 4. 窗格与智能体名称不一致

### 现象
在 Herdr 侧边栏修改了 Pane Label，但在 `herdr agent list` 中仍然显示随机生成的临时名称（如 `agent_9`）。

### 解决办法
1. 会话启动时，`~/.claude/hooks/herdr-agent-name-sync.sh` 会自动触发重命名；
2. 手动执行 `herdr-sync-names` 命令，脚本将批量扫描并比对，一键将 Pane 标签同步至 Agent 注册表。

---

## 5. 前台开窗不可见：用户界面没有任何新窗口或标签

### 现象
主控报告已经成功开窗并在后台运行了 Worker Agent，但人类用户在面前的终端界面中完全看不到任何新标签页或分屏，只有最初的窗口。

### 根因：Windows 与 WSL 双 Herdr 实例隔离
在 Windows 与 WSL 共存的机器上，Windows 宿主与 WSL 内部可以分别运行两套完全独立的 Herdr Server：
- Windows 实例：监听命名管道或 Windows 本地 Socket；
- WSL 实例：监听 Linux 原生 Unix Domain Socket（如 `~/.local/share/herdr/herdr.sock`）。

如果主控在 Windows PowerShell 下直接调用了 `herdr`，创建的 Tab/Pane 均属于 Windows Herdr 实例；而如果人类用户此时正通过 Windows Terminal 打开 WSL 并在其内部运行 Herdr 客户端，两端数据互不相通，导致前台没有任何视觉变化。

### 解决办法
1. **宿主环境识别与双端探针排查**：
   - **若主控处于 Linux / WSL 本机 shell**：直接调用本机 `herdr workspace list`，严禁误调用 `wsl -e`；
   - **若主控处于 Windows PowerShell**：通过双端探针排查前台活跃视口（仅 Windows PowerShell 下使用 `wsl.exe`）：
     ```powershell
     # Windows 探针
     herdr workspace list
     # WSL 探针（若 WSL 未安装/报错则平滑忽略，绝不把单端探针失败当任务失败，降级为纯 Windows 原生模式）
     wsl.exe -e bash -ic 'herdr workspace list'
     ```
   - **容错探针与平滑降级原则**：单端探针失败（如 WSL 未安装、未运行或命令找不到）绝不代表任务失败，直接平滑降级使用另一可用端（Windows 原生）。
2. **锁定前台活跃实例**：
   观察返回结果中 `focused: true` 以及 `label` 与当前项目相匹配的工作区；若 WSL 不可用，直接使用 Windows 原生实例。
3. **切换至对应执行通道**：
   - 若主控在 Linux / WSL 本机 shell：直接执行 `herdr ...`；
   - 若主控在 Windows PowerShell 且用户的界面在 WSL（且 WSL 可用）：后续所有命令前置 `wsl.exe -e bash -ic "herdr ..."`；
   - 若主控在 Windows PowerShell 且用户的界面在 Windows（或 WSL 未安装/不可用）：直接走原生 PowerShell `herdr ...`。
4. **优先使用显式标签页（`tab create --label`）**：
   对于竞技、测试或需要用户检查的任务，严禁仅做隐形分屏，必须创建带 `--label` 的独立 Tab，确保用户终端顶部即时渲染出清晰的标签卡。

