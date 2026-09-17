# Herdr Agent Name Sync Hook
# Synchronizes visible Herdr pane labels to agent names on session start / invocation.

param([string]$Action = "")

# Fast path: exit immediately if not running inside a Herdr managed pane
if ($env:HERDR_ENV -ne "1" -or [string]::IsNullOrWhiteSpace($env:HERDR_PANE_ID)) {
    Write-Output "{}"
    exit 0
}

try {
    $script = Join-Path $env:USERPROFILE ".ai-cli\tools\herdr_sync_names.py"
    if (Test-Path $script) {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = "python"
        $psi.Arguments = "`"$script`" --quiet"
        $psi.CreateNoWindow = $true
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        if ($proc -and -not $proc.WaitForExit(1000)) {
            # Let it finish asynchronously
        }
    }
} catch {
}

Write-Output "{}"
exit 0
