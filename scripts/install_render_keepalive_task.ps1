<#
.SYNOPSIS
    Installs a Windows Scheduled Task ("JobTool - Render Sync & Keepalive")
    that runs every 10 minutes to ping /healthz and push a fresh dashboard
    snapshot to Render (when RENDER_DASHBOARD_URL and DASHBOARD_SYNC_TOKEN are
    set as Windows User environment variables).
#>
$ErrorActionPreference = "Stop"

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Script = Join-Path $Root "scripts\sync_render_dashboard.py"
$TaskName = "JobTool - Render Sync & Keepalive"

$Cmd = @"
`$url = [Environment]::GetEnvironmentVariable('RENDER_DASHBOARD_URL','User')
`$tok = [Environment]::GetEnvironmentVariable('DASHBOARD_SYNC_TOKEN','User')
if (-not `$url) { exit 0 }
try { Invoke-WebRequest -Uri (`$url.TrimEnd('/') + '/healthz') -UseBasicParsing -TimeoutSec 30 | Out-Null } catch {}
if (`$tok) {
    `$env:RENDER_DASHBOARD_URL = `$url
    `$env:DASHBOARD_SYNC_TOKEN = `$tok
    & '$Py' '$Script' --push
}
"@

$WrapperPath = Join-Path $Root "scripts\render_keepalive_run.ps1"
Set-Content -Path $WrapperPath -Value $Cmd -Encoding UTF8

$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$WrapperPath`"" -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10)
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Pings Render /healthz and syncs latest JobTool dashboard snapshot every 10 minutes." -Force | Select-Object TaskName, State
Write-Host "Installed '$TaskName'. Set RENDER_DASHBOARD_URL and DASHBOARD_SYNC_TOKEN as User env vars to activate."
