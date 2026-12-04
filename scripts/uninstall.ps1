<#
.SYNOPSIS
    Herdr Toolkit Windows Uninstaller
#>

[CmdletBinding()]
param ()

$ErrorActionPreference = "Continue"
Write-Host "==> Uninstalling Herdr Toolkit (Windows)..." -ForegroundColor Yellow

# 1. 移除 Skill 链接
$CcSwitchSkills = Join-Path $env:USERPROFILE ".cc-switch\skills"
@("herdr-agent-runner", "herdr-failover") | ForEach-Object {
    $p = Join-Path $CcSwitchSkills $_
    if (Test-Path $p) {
        Remove-Item -Path $p -Recurse -Force
        Write-Host "-> Removed skill: $p"
    }
}

# 2. 移除 Bin 快捷方式
$AiCliBin = Join-Path $env:USERPROFILE ".ai-cli\bin"
@("herdr-watch.cmd", "herdr-sync-names.cmd", "herdr-failover.cmd", "herdr-quota.cmd") | ForEach-Object {
    $p = Join-Path $AiCliBin $_
    if (Test-Path $p) {
        Remove-Item -Path $p -Force
        Write-Host "-> Removed launcher: $p"
    }
}

# 3. 移除核心引擎
$AiCliTools = Join-Path $env:USERPROFILE ".ai-cli\tools"
$FailoverPy = Join-Path $AiCliTools "herdr_failover.py"
if (Test-Path $FailoverPy) {
    Remove-Item -Path $FailoverPy -Force
    Write-Host "-> Removed core engine: $FailoverPy"
}

@("herdr_quota.py", "herdr_quota_web.py", "quota_config.template.json", "quota_web.html", "quota_web.css", "quota_web.js") | ForEach-Object {
    $p = Join-Path $AiCliTools $_
    if (Test-Path $p) {
        Remove-Item -Path $p -Force
    }
}

Write-Host "==> Herdr Toolkit uninstalled from Windows." -ForegroundColor Green
