<#
.SYNOPSIS
Stops and removes the WSL Resource Guard Windows Companion Agent Scheduled Task.
#>
[CmdletBinding()]
param(
  [switch]$RemoveData
)

$ErrorActionPreference = 'Stop'

foreach ($task in @('WSLResourceGuardHostAgent', 'WSLResourceGuardBootWake')) {
  $existing = Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
  if ($existing) {
    Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $task -Confirm:$false
    Write-Host "Removed Scheduled Task: $task"
  }
}

Get-Process -Name 'wrg-host-agent' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

$DataDir = Join-Path $env:LOCALAPPDATA 'wsl-resource-guard'
if ($RemoveData -and (Test-Path -LiteralPath $DataDir)) {
  Remove-Item -LiteralPath $DataDir -Recurse -Force
  Write-Host "Removed data directory: $DataDir"
} else {
  $BinDir = Join-Path $DataDir 'bin'
  if (Test-Path -LiteralPath $BinDir) {
    Remove-Item -LiteralPath $BinDir -Recurse -Force
  }
  Write-Host "Removed binary. Config preserved at: $DataDir"
}
