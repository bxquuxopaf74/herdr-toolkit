@echo off
rem Herdr Failover - 可重定位启动器（Windows，随 Skill 一起分发）
rem 运行同目录下随包分发的 herdr_failover.py（依赖同目录 herdr_watch.py）。
rem 通过本机 python/py 启动，不依赖固定 C:\Users\20636、Y 盘路径或本机 PATH 包装器。
setlocal
set "SCRIPT_DIR=%~dp0"

set "PY_CMD="

rem 1) 优先 py -3（Windows 官方 Python launcher）
where py >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
    goto :run
)

rem 2) 回退 python
where python >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python"
    goto :run
)

rem 3) 回退 python3
where python3 >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=python3"
    goto :run
)

echo [ERROR] herdr-failover: 未找到 Python（py/python/python3）。请先安装 Python 3.9+ 并加入 PATH。 1>&2
echo         cc-switch 仅负责 Skill 分发，不保证安装 Python/Herdr/凭证。 1>&2
exit /b 2

:run
%PY_CMD% -B "%SCRIPT_DIR%herdr_failover.py" %*
exit /b %ERRORLEVEL%
