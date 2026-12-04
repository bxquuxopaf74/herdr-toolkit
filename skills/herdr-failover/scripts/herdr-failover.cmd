@echo off
rem Run the bundled Python entry point without generating bytecode.
setlocal
set "SCRIPT_DIR=%~dp0"

set "PY_CMD="

where py >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
    goto :run
)

where python >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
    goto :run
)

where python3 >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python3"
    goto :run
)

echo [ERROR] herdr-failover: Python 3.9+ is required. Add py, python, or python3 to PATH. 1>&2
echo         cc-switch distributes the skill files only. 1>&2
exit /b 2

:run
%PY_CMD% -B "%SCRIPT_DIR%herdr_failover.py" %*
exit /b %ERRORLEVEL%
