<#
.SYNOPSIS
    Stop and remove the AQMS-Logger Windows service.

.DESCRIPTION
    Run in Command Prompt or PowerShell opened "as administrator":

        powershell -NoProfile -ExecutionPolicy Bypass -File C:\aqms\logger\deploy\windows\uninstall-service.ps1

    The logger stops gracefully first (it closes the instruments and SQLite and tells the
    server watchdog "logger stopped"). The logger folder, config.yaml, .env, the database and
    the logs are kept. Afterwards nothing starts the logger at boot any more.
#>
[CmdletBinding()]
param(
    [string]$ServiceName = 'AQMS-Logger'
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Run this from Command Prompt or PowerShell opened with "Run as administrator".' -ForegroundColor Red
    exit 2
}

$service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if (-not $service) {
    Write-Host "Service $ServiceName is not installed; nothing to do."
    exit 0
}
if ($service.Status -ne 'Stopped') {
    Write-Host "Stopping $ServiceName (graceful, up to ~20 s) ..."
    Stop-Service -Name $ServiceName
    $service.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(60))
}
$out = & sc.exe delete $ServiceName
if ($LASTEXITCODE -ne 0) {
    Write-Host ($out -join "`n")
    Write-Host "Could not remove $ServiceName (above)." -ForegroundColor Red
    exit 1
}
Write-Host "Removed $ServiceName. The logger no longer starts at boot; its folder, data and logs are kept." -ForegroundColor Green
exit 0
