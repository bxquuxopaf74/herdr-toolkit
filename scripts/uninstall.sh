#!/usr/bin/env bash
# Herdr Toolkit WSL / Linux Uninstaller
set -euo pipefail

echo "==> Uninstalling Herdr Toolkit (WSL/Linux)..."

# 移除 CLI 入口
rm -f "$HOME/.local/bin/herdr-watch" "$HOME/.local/bin/herdr-sync-names"

# 移除 Skills 链接
rm -f "$HOME/.codex/skills/herdr-agent-runner" "$HOME/.claude/skills/herdr-agent-runner"

echo "==> Herdr Toolkit uninstalled from WSL/Linux."
