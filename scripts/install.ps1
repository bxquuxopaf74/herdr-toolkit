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
Copy-Item (Join-Path $ToolkitRoot "core\herdr_failover.py") (Join-Path $AiCliTools "herdr_failover.py") -Force
Copy-Item (Join-Path $ToolkitRoot "core\failover_config.template.json") (Join-Path $AiCliTools "failover_config.template.json") -Force
Copy-Item (Join-Path $ToolkitRoot "bin\herdr-watch.cmd") (Join-Path $AiCliBin "herdr-watch.cmd") -Force
Copy-Item (Join-Path $ToolkitRoot "bin\herdr-sync-names.cmd") (Join-Path $AiCliBin "herdr-sync-names.cmd") -Force
Copy-Item (Join-Path $ToolkitRoot "bin\herdr-failover.cmd") (Join-Path $AiCliBin "herdr-failover.cmd") -Force

Copy-Item (Join-Path $ToolkitRoot "core\herdr_quota.py") (Join-Path $AiCliTools "herdr_quota.py") -Force
@("herdr_quota_web.py", "quota_web.html", "quota_web.css", "quota_web.js") | ForEach-Object {
    Copy-Item (Join-Path $ToolkitRoot "core\$_") (Join-Path $AiCliTools $_) -Force
}
Copy-Item (Join-Path $ToolkitRoot "core\quota_config.template.json") (Join-Path $AiCliTools "quota_config.template.json") -Force
Copy-Item (Join-Path $ToolkitRoot "bin\herdr-quota.cmd") (Join-Path $AiCliBin "herdr-quota.cmd") -Force

# 2.5 生成可重定位运行时副本到 Skill（单源一致性，供 cc-switch 云同步）
$PackageScript = Join-Path $ToolkitRoot "scripts\package_failover.py"
if (Test-Path $PackageScript) {
    Write-Host "-> Packaging relocatable failover runtime into skill..." -ForegroundColor Yellow
    $PythonCmd = $null
    foreach ($c in @("py -3", "python", "python3")) {
        $first = ($c -split " ")[0]
        if (Get-Command $first -ErrorAction SilentlyContinue) { $PythonCmd = $c; break }
    }
    if ($PythonCmd) {
        & $PythonCmd.Split(" ") $PackageScript 2>$null | Out-Null
    } else {
        Write-Host "   [WARN] 未找到 Python，跳过运行时打包（Skill 副本将使用仓库内已生成副本）" -ForegroundColor DarkYellow
    }
}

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

$FailoverSkillDest = Join-Path $CcSwitchSkills "herdr-failover"
if (-not (Test-Path $FailoverSkillDest)) {
    New-Item -ItemType Directory -Path $FailoverSkillDest -Force | Out-Null
}
Copy-Item (Join-Path $ToolkitRoot "skills\herdr-failover\*") $FailoverSkillDest -Recurse -Force

# 5. 检查 PATH
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($UserPath -notlike "*$AiCliBin*") {
    Write-Host "-> Adding $AiCliBin to User PATH..." -ForegroundColor Yellow
    [Environment]::SetEnvironmentVariable("Path", "$AiCliBin;$UserPath", "User")
}

Write-Host "==> Herdr Toolkit Windows installation completed successfully!" -ForegroundColor Green
