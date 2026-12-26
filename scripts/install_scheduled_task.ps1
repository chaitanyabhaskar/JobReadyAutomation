<#
.SYNOPSIS
    Registers the jobtool Windows Task Scheduler task with two daily triggers.

.DESCRIPTION
    Creates a scheduled task named "JobTool - Automated Job Application" that runs the
    jobtool entrypoint twice a day:

        * Morning   trigger  -> 10:00 AM IST
        * Afternoon trigger  -> 03:00 PM IST

    Each trigger launches ONE short-lived process (one Run), matching the design's
    "no daemon, one short-lived process per trigger" model. The task:

        * Runs as the CURRENT interactive user (least privilege) -- NOT elevated,
          NOT SYSTEM. WhatsApp Web and the browser storage-state sessions belong to
          this user's profile, so the task must run as that user.
        * Runs only when the user is logged on (interactive logon), because the
          browser automation drives real, visible sessions.
        * Does NOT wake the machine or catch up on missed windows (Req 8.4): a trigger
          that did not fire is simply skipped, and the next Run reads current CSV state.

    IST handling
    ------------
    Windows Task Scheduler triggers fire on the HOST's LOCAL clock; triggers created by
    this script are plain daily times with no embedded timezone. There are two ways to
    get 10:00 / 15:00 IST:

        1. Host clock IS IST (recommended for an India-based host). Leave -LocalTimeIsIST
           as the default ($true). The triggers are created literally at 10:00 and 15:00.

        2. Host clock is a DIFFERENT timezone. Pass -LocalTimeIsIST:$false and the script
           converts 10:00 / 15:00 IST (UTC+05:30) into the host's local equivalent before
           creating the triggers. The computed local times are printed so you can verify.

    This script is NON-DESTRUCTIVE and prints exactly what it will do. Nothing is
    registered until you confirm (unless -Force is supplied). An existing task of the
    same name is reported; re-run with -Force to replace it.

.PARAMETER TaskName
    Name of the scheduled task. Default: "JobTool - Automated Job Application".

.PARAMETER AppRoot
    The jobtool application root (contains config.json, state/, tracker.csv, logs/).
    Passed to the Run via the JOBTOOL_APP_ROOT environment variable and used as the
    task's working directory. Defaults to the repository root (parent of this script's
    folder).

.PARAMETER PythonExe
    Path to the Python interpreter that has jobtool installed. Defaults to the venv
    interpreter at <repo>/.venv/Scripts/python.exe if present, otherwise "python".

.PARAMETER LocalTimeIsIST
    When $true (default), the host clock is assumed to already be IST and triggers are
    created at the literal times. When $false, 10:00 / 15:00 IST are converted to the
    host's local time.

.PARAMETER Force
    Register the task without the interactive confirmation prompt, replacing any
    existing task with the same name.

.EXAMPLE
    # India host whose clock is IST -- preview, then confirm:
    .\scripts\install_scheduled_task.ps1

.EXAMPLE
    # Host clock is NOT IST (e.g. UTC); convert the IST times and register non-interactively:
    .\scripts\install_scheduled_task.ps1 -LocalTimeIsIST:$false -Force

.NOTES
    Uninstall with scripts\uninstall_scheduled_task.ps1 (or the documented command therein).
#>

[CmdletBinding()]
param(
    [string]$TaskName = "JobTool - Automated Job Application",
    [string]$AppRoot,
    [string]$PythonExe,
    [bool]$LocalTimeIsIST = $true,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

# --- Resolve defaults -------------------------------------------------------

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot  = Split-Path -Parent $scriptDir

if (-not $AppRoot)   { $AppRoot = $repoRoot }
$AppRoot = (Resolve-Path -LiteralPath $AppRoot).Path

if (-not $PythonExe) {
    $venvPython = Join-Path $repoRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPython) { $PythonExe = $venvPython } else { $PythonExe = "python" }
}

# The Run entrypoint. The console script "jobtool" and "python -m jobtool.run" are
# equivalent; we invoke the module via the venv interpreter so no PATH lookup is needed.
$programArguments = "-m jobtool.run"

# --- Compute trigger times (IST -> host local if needed) --------------------

# IST is a fixed offset: UTC+05:30 (no daylight saving).
$istOffset = [TimeSpan]::FromHours(5) + [TimeSpan]::FromMinutes(30)

function Convert-ISTToLocal {
    param([int]$Hour, [int]$Minute)
    # Build the IST wall-clock instant for an arbitrary reference date, then express it
    # in the host's local timezone. Date is irrelevant for a daily trigger's time-of-day.
    $refDate   = [datetime]::new(2000, 1, 1, $Hour, $Minute, 0, [DateTimeKind]::Unspecified)
    $istAsUtc  = [datetime]::SpecifyKind($refDate - $istOffset, [DateTimeKind]::Utc)
    return $istAsUtc.ToLocalTime()
}

if ($LocalTimeIsIST) {
    $morning   = [datetime]::Today.AddHours(10)   # 10:00 local == 10:00 IST (host is IST)
    $afternoon = [datetime]::Today.AddHours(15)   # 15:00 local == 15:00 IST
    $evening   = [datetime]::Today.AddHours(21)   # 21:00 local == 21:00 IST (9:00 PM)
    $tzNote    = "host clock assumed to be IST; triggers use literal 10:00 / 15:00 / 21:00"
} else {
    $morning   = Convert-ISTToLocal -Hour 10 -Minute 0
    $afternoon = Convert-ISTToLocal -Hour 15 -Minute 0
    $evening   = Convert-ISTToLocal -Hour 21 -Minute 0
    $tzNote    = "converted 10:00 / 15:00 / 21:00 IST to host local time ($([TimeZoneInfo]::Local.DisplayName))"
}

$morningStr   = $morning.ToString("hh:mm tt")
$afternoonStr = $afternoon.ToString("hh:mm tt")
$eveningStr   = $evening.ToString("hh:mm tt")

# --- Print the plan (non-destructive preview) -------------------------------

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "=== JobTool scheduled-task install plan ===" -ForegroundColor Cyan
Write-Host "  Task name        : $TaskName"
Write-Host "  Already exists   : $([bool]$existing)"
Write-Host "  Run as user      : $env:USERDOMAIN\$env:USERNAME  (least privilege, NOT elevated)"
Write-Host "  Logon type       : Interactive (runs only when this user is logged on)"
Write-Host "  Working dir      : $AppRoot"
Write-Host "  JOBTOOL_APP_ROOT : $AppRoot"
Write-Host "  Interpreter      : $PythonExe"
Write-Host "  Command          : `"$PythonExe`" $programArguments"
Write-Host "  Timezone note    : $tzNote"
Write-Host "  Morning trigger  : daily at $morningStr (target 10:00 AM IST)"
Write-Host "  Afternoon trigger: daily at $afternoonStr (target 03:00 PM IST)"
Write-Host "  Evening trigger  : daily at $eveningStr (target 09:00 PM IST)"
Write-Host "  Missed windows   : NOT caught up (StartWhenAvailable disabled)"
Write-Host ""

if ($existing -and -not $Force) {
    Write-Host "A task named '$TaskName' already exists. Re-run with -Force to replace it, " -ForegroundColor Yellow -NoNewline
    Write-Host "or choose 'Y' below to replace it now." -ForegroundColor Yellow
}

if (-not $Force) {
    $answer = Read-Host "Register this scheduled task now? [y/N]"
    if ($answer -notin @("y", "Y", "yes", "Yes")) {
        Write-Host "Aborted. No changes were made." -ForegroundColor Yellow
        return
    }
}

# --- Build and register the task --------------------------------------------

$action = New-ScheduledTaskAction `
    -Execute $PythonExe `
    -Argument $programArguments `
    -WorkingDirectory $AppRoot

$triggerMorning   = New-ScheduledTaskTrigger -Daily -At $morning
$triggerAfternoon = New-ScheduledTaskTrigger -Daily -At $afternoon
$triggerEvening   = New-ScheduledTaskTrigger -Daily -At $evening

# Run as the current interactive user, least privilege (-RunLevel Limited), only when
# that user is logged on (-LogonType Interactive).
$principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

# Settings: do not wake the machine, do not catch up on missed windows (Req 8.4),
# allow the short-lived Run to start on battery, and let the Run Lock (not the
# scheduler) guard against overlap -- so permit the scheduler default of not
# starting a new instance while one is running as an extra safety net.
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable:$false `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::FromHours(1))

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger @($triggerMorning, $triggerAfternoon, $triggerEvening) `
    -Principal $principal `
    -Settings $settings `
    -Description "Runs the jobtool automated job application tool three times daily (10:00 AM / 03:00 PM / 09:00 PM IST). One short-lived process per trigger; runs as the current user." `
    -Force | Out-Null

Write-Host ""
Write-Host "Registered scheduled task '$TaskName' with two daily triggers." -ForegroundColor Green
Write-Host "Inspect it with:  Get-ScheduledTask -TaskName `"$TaskName`" | Get-ScheduledTaskInfo"
Write-Host "Run it on demand: Start-ScheduledTask -TaskName `"$TaskName`""
Write-Host "Uninstall with:   .\scripts\uninstall_scheduled_task.ps1 -TaskName `"$TaskName`""
Write-Host ""
