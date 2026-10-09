#!/usr/bin/env bash
# Herdr Toolkit WSL / Linux Uninstaller
set -euo pipefail

echo "==> Uninstalling Herdr Toolkit (WSL/Linux)..."

# 移除 CLI 入口
rm -f "$HOME/.local/bin/herdr-watch" "$HOME/.local/bin/herdr-sync-names" "$HOME/.local/bin/herdr-failover"

# 移除核心引擎
rm -f "$HOME/.ai-cli/tools/herdr_failover.py"

# 移除 Skills 链接
rm -f "$HOME/.codex/skills/herdr-agent-runner" "$HOME/.claude/skills/herdr-agent-runner"
rm -f "$HOME/.codex/skills/herdr-failover" "$HOME/.claude/skills/herdr-failover"

echo "==> Herdr Toolkit uninstalled from WSL/Linux."
