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

# Stop only the task and processes associated with this installation.
$Task = Get-ScheduledTask -TaskName $TaskName -TaskPath '\' -ErrorAction SilentlyContinue
if ($Task -and $Task.State -eq 'Running') {
  Stop-ScheduledTask -InputObject $Task
}
Get-Process -Name 'wrg-host-agent' -ErrorAction SilentlyContinue |
  Where-Object { $_.Path -eq $TargetExe } |
  ForEach-Object {
    if (-not $_.HasExited) { $_.Kill() }
    if (-not $_.WaitForExit(10000)) { throw "Timed out stopping $TargetExe" }
  }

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
  [IO.File]::WriteAllText($ConfigPath, $defaultCfg, [Text.UTF8Encoding]::new($false))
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

$StartedAt = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
Start-ScheduledTask -TaskName $TaskName -TaskPath '\'
$SnapshotPath = Join-Path $DataDir 'host-snapshot.json'
$Wait = [Diagnostics.Stopwatch]::StartNew()
do {
  try {
    $Snapshot = Get-Content -LiteralPath $SnapshotPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $Observed = $Snapshot.observed_at
    $Now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
    if (($Observed -is [decimal] -or $Observed -is [double] -or $Observed -is [long] -or $Observed -is [int]) -and
        $Observed -ge $StartedAt -and $Observed -le $Now + 0.001 -and
        $Snapshot.schema -eq 1 -and $Snapshot.source -eq 'windows-agent' -and
        (Get-ScheduledTask -TaskName $TaskName -TaskPath '\').State -eq 'Running') {
      break
    }
  } catch [System.IO.IOException], [System.Management.Automation.ItemNotFoundException], [System.ArgumentException] {
    # The first atomic snapshot may still be pending.
  }
  if ($Wait.Elapsed.TotalSeconds -ge 30) { throw "No fresh host snapshot from $TaskName at $SnapshotPath" }
  Start-Sleep -Milliseconds 250
} while ($true)
Write-Host "Installed and verified: $TargetExe (observed_at=$Observed)"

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
