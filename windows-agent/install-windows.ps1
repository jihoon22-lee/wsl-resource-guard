<#
.SYNOPSIS
Installs WSL Resource Guard Windows Companion Agent (wrg-host-agent.exe) as a per-user Scheduled Task.
#>
[CmdletBinding()]
param(
  [string]$BinaryPath = (Join-Path $PSScriptRoot 'wrg-host-agent.exe'),
  [int]$IntervalSeconds = 15,
  [switch]$RegisterWslBoot,
  [string]$WslDistro = ''
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $BinaryPath)) {
  throw "wrg-host-agent.exe not found at: $BinaryPath"
}

$DataDir = Join-Path $env:LOCALAPPDATA 'wsl-resource-guard'
$BinDir = Join-Path $DataDir 'bin'
$TargetExe = Join-Path $BinDir 'wrg-host-agent.exe'
$ConfigPath = Join-Path $DataDir 'agent-config.json'
$TaskName = 'WSLResourceGuardHostAgent'

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

# Stop any running instance before replacing binary.
Get-Process -Name 'wrg-host-agent' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 300

Copy-Item -LiteralPath $BinaryPath -Destination $TargetExe -Force

if (-not (Test-Path -LiteralPath $ConfigPath)) {
  $defaultCfg = @{
    interval_seconds = $IntervalSeconds
    watchdog_enabled = $true
    watchdog_timeout_seconds = 180
    resume_grace_seconds = 120
    toast_enabled = $true
    discord_webhook_url = ''
    webhook_url = ''
  } | ConvertTo-Json -Depth 3
  Set-Content -LiteralPath $ConfigPath -Value $defaultCfg -Encoding UTF8
}

$Action = New-ScheduledTaskAction -Execute $TargetExe -Argument "--dir `"$DataDir`""
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -StartWhenAvailable `
  -RestartCount 3 `
  -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -MultipleInstances IgnoreNew

Register-ScheduledTask `
  -TaskName $TaskName `
  -Action $Action `
  -Trigger $Trigger `
  -Settings $Settings `
  -Description 'WSL Resource Guard native Windows host metrics collector and WSL heartbeat watchdog' `
  -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName

if ($RegisterWslBoot) {
  $WslTaskName = 'WSLResourceGuardBootWake'
  $wslArgs = if ($WslDistro) { "-d `"$WslDistro`" -- /usr/bin/true" } else { '-- /usr/bin/true' }
  $wslAction = New-ScheduledTaskAction -Execute 'wsl.exe' -Argument $wslArgs
  $wslTrigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $wslSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
  Register-ScheduledTask -TaskName $WslTaskName -Action $wslAction -Trigger $wslTrigger -Settings $wslSettings `
    -Description 'Wake WSL on Windows logon so systemd and wrg-services-restore start automatically' -Force | Out-Null
  Write-Host "Registered optional WSL logon wake task: $WslTaskName"
}

Start-Sleep -Seconds 2
$SnapshotPath = Join-Path $DataDir 'host-snapshot.json'
if (Test-Path -LiteralPath $SnapshotPath) {
  Write-Host "Installed and verified: $TargetExe"
  Write-Host "Snapshot ready: $SnapshotPath"
} else {
  Write-Warning "Installed $TargetExe and started $TaskName, but $SnapshotPath not observed yet."
}
