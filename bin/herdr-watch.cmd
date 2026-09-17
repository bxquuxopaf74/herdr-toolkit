@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
if exist "%SCRIPT_DIR%..\core\herdr_watch.py" (
    python "%SCRIPT_DIR%..\core\herdr_watch.py" %*
) else (
    python "%USERPROFILE%\.ai-cli\tools\herdr_watch.py" %*
)
