#!/usr/bin/env bash
# Herdr Agent Name Sync Hook (WSL / Linux)
if [ "$HERDR_ENV" != "1" ] || [ -z "$HERDR_PANE_ID" ]; then
    echo "{}"
    exit 0
fi

sync_py="$HOME/.ai-cli/tools/herdr_sync_names.py"
if [ ! -f "$sync_py" ]; then
    sync_py="/mnt/c/Users/20636/.ai-cli/tools/herdr_sync_names.py"
fi

if [ -f "$sync_py" ]; then
    python3 "$sync_py" --quiet 2>/dev/null >/dev/null &
fi

echo "{}"
exit 0
