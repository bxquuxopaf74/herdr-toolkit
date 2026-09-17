@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
if exist "%SCRIPT_DIR%..\core\herdr_sync_names.py" (
    python "%SCRIPT_DIR%..\core\herdr_sync_names.py" %*
) else (
    python "%USERPROFILE%\.ai-cli\tools\herdr_sync_names.py" %*
)
