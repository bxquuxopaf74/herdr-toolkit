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
cp -f "$TOOLKIT_ROOT/core/herdr_quota.py" "$HOME/.ai-cli/tools/herdr_quota.py"
cp -f "$TOOLKIT_ROOT/core/herdr_quota_web.py" "$TOOLKIT_ROOT/core/quota_web."{html,css,js} "$HOME/.ai-cli/tools/"
cp -f "$TOOLKIT_ROOT/core/quota_config.template.json" "$HOME/.ai-cli/tools/quota_config.template.json"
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
cp -f "$TOOLKIT_ROOT/bin/herdr-quota" "$HOME/.local/bin/herdr-quota"
chmod +x "$HOME/.local/bin/herdr-quota"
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
# 6.1 软链到 Codex / Claude（单源直读仓库，天然避免副本漂移）
#     注意：若 skills 根目录本身是软链（例如被执行过 cc_sync_pull 后
#     指向 ~/.cc-switch/skills），直接 ln -sfn 会在其内部嵌套出同名自指链，
#     故此处检测到软链即跳过并告警，交由使用者决定。
for skills_root in "$HOME/.codex/skills" "$HOME/.claude/skills"; do
    if [ -L "$skills_root" ]; then
        echo "   [WARN] $skills_root 是软链 -> $(readlink "$skills_root")，跳过以免嵌套自指链接"
        continue
    fi
    mkdir -p "$skills_root"
    for skill in herdr-agent-runner herdr-watch herdr-failover; do
        [ -d "$TOOLKIT_ROOT/skills/$skill" ] || continue
        ln -sfn "$TOOLKIT_ROOT/skills/$skill" "$skills_root/$skill"
    done
done

# 6.2 复制副本到 cc-switch（供云同步分发；派生自单源，请勿手改）
#     统一刷新全部 herdr 技能，并清理运行时 __pycache__，避免脏文件混入云快照。
for skill in herdr-agent-runner herdr-watch herdr-failover; do
    [ -d "$TOOLKIT_ROOT/skills/$skill" ] || continue
    dst="$HOME/.cc-switch/skills/$skill"
    mkdir -p "$dst"
    cp -a "$TOOLKIT_ROOT/skills/$skill/." "$dst/"
    find "$dst" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
done
echo "   Register and distribute herdr skills with cc-switch skills sync."

echo "==> Herdr Toolkit WSL/Linux installation completed successfully!"
