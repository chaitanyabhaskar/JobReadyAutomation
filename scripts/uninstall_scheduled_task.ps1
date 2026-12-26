<#
.SYNOPSIS
    Unregisters the jobtool Windows Task Scheduler task.

.DESCRIPTION
    Removes the scheduled task created by install_scheduled_task.ps1. This is
    NON-DESTRUCTIVE with respect to your data: it only deletes the task definition.
    It does NOT touch config.json, the tracker.csv, saved sessions under state/, or
    any logs.

    The script prints what it will do and asks for confirmation unless -Force is given.

.PARAMETER TaskName
    Name of the scheduled task to remove.
    Default: "JobTool - Automated Job Application".

.PARAMETER Force
    Skip the interactive confirmation prompt.

.EXAMPLE
    .\scripts\uninstall_scheduled_task.ps1

.EXAMPLE
    .\scripts\uninstall_scheduled_task.ps1 -Force

.NOTES
    Equivalent one-liner (documented alternative):
        Unregister-ScheduledTask -TaskName "JobTool - Automated Job Application" -Confirm:$false
#>

[CmdletBinding()]
param(
    [string]$TaskName = "JobTool - Automated Job Application",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "=== JobTool scheduled-task uninstall plan ===" -ForegroundColor Cyan
Write-Host "  Task name      : $TaskName"
Write-Host "  Found          : $([bool]$existing)"
Write-Host "  Action         : delete the task definition only (no data is removed)"
Write-Host ""

if (-not $existing) {
    Write-Host "No scheduled task named '$TaskName' was found. Nothing to do." -ForegroundColor Yellow
    return
}

if (-not $Force) {
    $answer = Read-Host "Unregister this scheduled task now? [y/N]"
    if ($answer -notin @("y", "Y", "yes", "Yes")) {
        Write-Host "Aborted. No changes were made." -ForegroundColor Yellow
        return
    }
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false

Write-Host ""
Write-Host "Unregistered scheduled task '$TaskName'." -ForegroundColor Green
Write-Host "Your config, tracker, sessions, and logs were left untouched."
Write-Host ""
