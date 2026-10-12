#!/usr/bin/env bash
# Herdr Toolkit WSL / Linux Installer
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOLKIT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

echo "==> Installing Herdr Toolkit for WSL/Linux from $TOOLKIT_ROOT"

# 1. 确保必要目录存在
mkdir -p "$HOME/.ai-cli/bin" "$HOME/.ai-cli/tools" "$HOME/.claude/hooks" "$HOME/.codex/skills" "$HOME/.claude/skills" "$HOME/.local/bin"

# 2. 安装核心 Python 模块
echo "-> Deploying core engines to ~/.ai-cli/tools/..."
cp -f "$TOOLKIT_ROOT/core/herdr_watch.py" "$HOME/.ai-cli/tools/herdr_watch.py"
cp -f "$TOOLKIT_ROOT/core/herdr_sync_names.py" "$HOME/.ai-cli/tools/herdr_sync_names.py"
cp -f "$TOOLKIT_ROOT/core/herdr_failover.py" "$HOME/.ai-cli/tools/herdr_failover.py"
cp -f "$TOOLKIT_ROOT/core/failover_config.template.json" "$HOME/.ai-cli/tools/failover_config.template.json"
chmod +x "$HOME/.ai-cli/tools/"*.py

# 2.5 生成可重定位运行时副本到 Skill（单源一致性，供 cc-switch 云同步）
if [ -f "$TOOLKIT_ROOT/scripts/package_failover.py" ]; then
    echo "-> Packaging relocatable failover runtime into skill..."
    python3 "$TOOLKIT_ROOT/scripts/package_failover.py"
fi

# 3. 安装命令行入口脚本
echo "-> Installing CLI binaries to ~/.local/bin/..."
cp -f "$TOOLKIT_ROOT/bin/herdr-watch" "$HOME/.local/bin/herdr-watch"
cp -f "$TOOLKIT_ROOT/bin/herdr-sync-names" "$HOME/.local/bin/herdr-sync-names"
cp -f "$TOOLKIT_ROOT/bin/herdr-failover" "$HOME/.local/bin/herdr-failover"
chmod +x "$HOME/.local/bin/herdr-watch" "$HOME/.local/bin/herdr-sync-names" "$HOME/.local/bin/herdr-failover"

# 4. 安装/更新智能授权包装脚本到 /usr/local/bin (需 sudo)
#    包装脚本内部自带 WSL / 原生 Linux 平台判定，双端均可安全部署
if [ -d "$TOOLKIT_ROOT/wrappers" ]; then
    echo "-> Installing authorization wrappers to /usr/local/bin/..."
    for wrapper in codex claude agy hermes copilot; do
        if [ -f "$TOOLKIT_ROOT/wrappers/$wrapper" ]; then
            sudo cp -f "$TOOLKIT_ROOT/wrappers/$wrapper" "/usr/local/bin/$wrapper"
            sudo chmod 755 "/usr/local/bin/$wrapper"
        fi
    done
fi

# 5. 安装 Hooks
echo "-> Installing hooks into ~/.claude/hooks/..."
cp -f "$TOOLKIT_ROOT/hooks/"* "$HOME/.claude/hooks/"
chmod +x "$HOME/.claude/hooks/"*.sh 2>/dev/null || true

# 6. 链接 Skills
echo "-> Linking skills into Codex and Claude environments..."
if [ -d "$TOOLKIT_ROOT/skills/herdr-agent-runner" ]; then
    ln -sfn "$TOOLKIT_ROOT/skills/herdr-agent-runner" "$HOME/.codex/skills/herdr-agent-runner"
    ln -sfn "$TOOLKIT_ROOT/skills/herdr-agent-runner" "$HOME/.claude/skills/herdr-agent-runner"
fi
if [ -d "$TOOLKIT_ROOT/skills/herdr-watch" ]; then
    ln -sfn "$TOOLKIT_ROOT/skills/herdr-watch" "$HOME/.codex/skills/herdr-watch"
    ln -sfn "$TOOLKIT_ROOT/skills/herdr-watch" "$HOME/.claude/skills/herdr-watch"
fi
if [ -d "$TOOLKIT_ROOT/skills/herdr-failover" ]; then
    mkdir -p "$HOME/.cc-switch/skills/herdr-failover"
    cp -a "$TOOLKIT_ROOT/skills/herdr-failover/." "$HOME/.cc-switch/skills/herdr-failover/"
    echo "   Register and distribute herdr-failover with cc-switch skills import-from-apps / skills sync."
fi

echo "==> Herdr Toolkit WSL/Linux installation completed successfully!"
