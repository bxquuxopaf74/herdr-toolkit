@echo off
setlocal
set "SCRIPT_DIR=%~dp0"

set "PY_CMD="
where py >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
    goto :found_py
)
where python >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
    goto :found_py
)
where python3 >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python3"
    goto :found_py
)
echo [ERROR] herdr-quota: Python not found (py/python/python3). Please install Python 3.9+ and add it to PATH. 1>&2
exit /b 2

:found_py
if exist "%SCRIPT_DIR%..\core\herdr_quota.py" (
    %PY_CMD% "%SCRIPT_DIR%..\core\herdr_quota.py" %*
    exit /b %ERRORLEVEL%
)
if exist "%USERPROFILE%\.ai-cli\tools\herdr_quota.py" (
    %PY_CMD% "%USERPROFILE%\.ai-cli\tools\herdr_quota.py" %*
    exit /b %ERRORLEVEL%
)
echo [ERROR] herdr-quota: runtime herdr_quota.py not found in core\ or %%USERPROFILE%%\.ai-cli\tools\. 1>&2
exit /b 2
