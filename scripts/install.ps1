<#
.SYNOPSIS
    Herdr Toolkit Windows Installer
.DESCRIPTION
    Installs Herdr Toolkit binaries, hooks, and skills into user environment.
#>

[CmdletBinding()]
param (
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ToolkitRoot = (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Definition))
Write-Host "==> Installing Herdr Toolkit from $ToolkitRoot" -ForegroundColor Cyan

# 1. 确保核心目录存在
$AiCliBin = Join-Path $env:USERPROFILE ".ai-cli\bin"
$AiCliTools = Join-Path $env:USERPROFILE ".ai-cli\tools"
$ClaudeHooks = Join-Path $env:USERPROFILE ".claude\hooks"
$CcSwitchSkills = Join-Path $env:USERPROFILE ".cc-switch\skills"

@($AiCliBin, $AiCliTools, $ClaudeHooks, $CcSwitchSkills) | ForEach-Object {
    if (-not (Test-Path $_)) {
        New-Item -ItemType Directory -Path $_ -Force | Out-Null
    }
}

# 2. 安装/更新核心 Python 模块与启动脚本
Write-Host "-> Deploying core engines and launchers to ~/.ai-cli/..." -ForegroundColor Yellow
Copy-Item (Join-Path $ToolkitRoot "core\herdr_watch.py") (Join-Path $AiCliTools "herdr_watch.py") -Force
Copy-Item (Join-Path $ToolkitRoot "core\herdr_sync_names.py") (Join-Path $AiCliTools "herdr_sync_names.py") -Force
Copy-Item (Join-Path $ToolkitRoot "bin\herdr-watch.cmd") (Join-Path $AiCliBin "herdr-watch.cmd") -Force
Copy-Item (Join-Path $ToolkitRoot "bin\herdr-sync-names.cmd") (Join-Path $AiCliBin "herdr-sync-names.cmd") -Force

# 3. 安装 Hooks
Write-Host "-> Deploying hooks to ~/.claude/hooks/..." -ForegroundColor Yellow
Copy-Item (Join-Path $ToolkitRoot "hooks\*") $ClaudeHooks -Recurse -Force

# 4. 安装 Skills
Write-Host "-> Installing Skills into ~/.cc-switch/skills/..." -ForegroundColor Yellow
$RunnerSkillDest = Join-Path $CcSwitchSkills "herdr-agent-runner"
if (-not (Test-Path $RunnerSkillDest)) {
    New-Item -ItemType Directory -Path $RunnerSkillDest -Force | Out-Null
}
Copy-Item (Join-Path $ToolkitRoot "skills\herdr-agent-runner\*") $RunnerSkillDest -Recurse -Force

$WatchSkillDest = Join-Path $CcSwitchSkills "herdr-watch"
if (-not (Test-Path $WatchSkillDest)) {
    New-Item -ItemType Directory -Path $WatchSkillDest -Force | Out-Null
}
Copy-Item (Join-Path $ToolkitRoot "skills\herdr-watch\*") $WatchSkillDest -Recurse -Force

# 5. 检查 PATH
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($UserPath -notlike "*$AiCliBin*") {
    Write-Host "-> Adding $AiCliBin to User PATH..." -ForegroundColor Yellow
    [Environment]::SetEnvironmentVariable("Path", "$AiCliBin;$UserPath", "User")
}

Write-Host "==> Herdr Toolkit Windows installation completed successfully!" -ForegroundColor Green
