# 本机多 AI CLI 授权模式与启动矩阵

本文档详细记录当前本机环境中主流 AI CLI 的授权命令映射、免审核参数、底层拦截策略与最佳实践场景。

---

## 全量 CLI 矩阵对照表

| CLI 名称 | 快捷别名 | 完整命令与免审核参数 | 对应包装器位置 | 授权原理与沙箱解禁机制 | 推荐场景 |
| :--- | :---: | :--- | :--- | :--- | :--- |
| **Codex** | `cxd` | `codex --dangerously-bypass-approvals-and-sandbox` | `/usr/local/bin/codex` | 1. `approval_policy = "never"` 跳过所有确认<br>2. `sandbox_mode = "danger-full-access"` 解除 Linux 沙箱对 `herdr.sock` 的阻断 | 代码实现、大模块重构、高复杂度算法、自动化开发 |
| **CodeBuddy** | `cby` | `codebuddy-yolo` (`--dangerously-skip-permissions --permission-mode bypassPermissions --subagent-permission-mode bypassPermissions`) | `~/.ai-cli/shell/shortcuts.bash` | 完全放行主 Agent 与子 Agent 工具调用，绕过一切交互确认窗口 | 全栈业务交付、长链业务逻辑编写、双轮 Tool Calling 交互 |
| **Claude Code** | `cmy` | `claude --dangerously-skip-permissions` | `/usr/local/bin/claude` | 自动开启 dangerous mode 且静默跳过启动确认提示词 | 复杂项目架构评审、多仓库检索、技术选型分析、快速排障 |
| **Agy (Antigravity)** | `agy` | `agy --dangerously-skip-permissions` | `/usr/local/bin/agy` | 1. 自动从 `~/.bashrc` 兜底补齐密钥<br>2. 自动设置 `WSLENV=GEMINI_API_KEY/w:...` 跨环境透传至 Win32 进程<br>3. 自动适配 WSL UNC 路径 `--add-dir` | Gemini 3.8 Flash 高频推理、海量上下文长文本消化与技术方案草拟 |
| **Hermes** | `hmy` | `hermes --yolo` | `/usr/local/bin/hermes` | 自动注入 `HERMES_YOLO_MODE=1` 环境变量，冻结运行时审批检查 | 本地模型辅助、开源模型轻量工具集成、独立函数调用 |
| **Pi** | `piy` | `pi -a` | 系统自带 | `-a` 自动接受命令执行 | 极简问答、轻量终端脚本测试 |
| **Grok** | `gky` | `grok --always-approve --permission-mode bypassPermissions` | 系统自带 | 完全放行工具与实时搜索审批 | 实时联网检索、最新资讯技术交叉求证 |

---

## 别名与快捷方式定义位置

本机的快捷命令由以下文件集中管理并自动加载：
- **WSL / Bash**：`C:\Users\20636\.ai-cli\shell\shortcuts.bash`
- **Windows / PowerShell**：`C:\Users\20636\.ai-cli\shell\shortcuts.ps1`
- **Windows 批处理**：`C:\Users\20636\.ai-cli\bin\*.cmd`

---

## 安全与防呆设计

1. **子命令隔离保护**：
   - 包装脚本（如 `codex`）能够智能识别 `doctor`、`update`、`mcp`、`plugin`、`login` 等维护类子命令，在执行维护命令时**绝不追加 bypass 参数**，保证官方诊断与升级工具不受干扰。
2. **会话恢复（Resume）精准注入**：
   - 当检测到第一个参数为 `resume` 时（例如 `codex resume <session_id>`），包装器会自动将参数重组为：
     `codex resume --dangerously-bypass-approvals-and-sandbox <session_id>`
   - 确保从历史中断处唤醒的智能体依然处于全免审核工作流中。
