<#
.SYNOPSIS
  Installs the daily Dograh upstream-sync task in Windows Task Scheduler.

.DESCRIPTION
  The task wakes WSL at 08:00 every day and runs
  scripts/upstream-sync/run-sync.sh inside the given distro. It starts even
  if the previous run finished late (StartWhenAvailable) and never overlaps
  itself (MultipleInstances IgnoreNew).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install-task.ps1
  powershell -ExecutionPolicy Bypass -File install-task.ps1 -Time "07:30" -Distro "Ubuntu-22.04"
#>
param(
    [string]$TaskName = "AberaDograh-UpstreamSync",
    [string]$Time = "08:00",
    [string]$Distro = "Ubuntu-22.04",
    [string]$WslRepoPath = "/mnt/d/Repositorios/abera/abera-dograh",
    [ValidateSet("Daily", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")]
    [string[]]$Days = @("Daily")
)

$ErrorActionPreference = "Stop"

$entry = "$WslRepoPath/scripts/upstream-sync/run-sync.sh"
$actionArgs = "-d $Distro -- bash $entry"

$action = New-ScheduledTaskAction -Execute "wsl.exe" -Argument $actionArgs

$triggerArgs = @{ At = $Time }
if ($Days -contains "Daily") {
    $trigger = New-ScheduledTaskTrigger -Daily @triggerArgs
} else {
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Days @triggerArgs
}

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 6) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

Write-Host "Tarea '$TaskName' instalada: diario a las $Time -> wsl.exe $actionArgs"
Write-Host "Para probarla ahora:  Start-ScheduledTask -TaskName $TaskName"
Write-Host "Para verla:           Get-ScheduledTask -TaskName $TaskName"
