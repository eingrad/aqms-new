<#
.SYNOPSIS
    Install or update the AQMS station logger as a Windows service that starts at boot.

.DESCRIPTION
    Run on the station PC, in Command Prompt or PowerShell opened "as administrator":

        powershell -NoProfile -ExecutionPolicy Bypass -File C:\aqms\logger\deploy\windows\install-service.ps1

    Safe to run again at any time: after updating the logger's code, after editing
    config.yaml or .env, or to repair the service settings. In order it:
      1. checks the PC: administrator, logger folder outside OneDrive, config.yaml present,
         NSSM 2.24-101 or newer, no other copy of the logger running; lists any old way of
         starting the logger (Startup folder, scheduled task or Run key that runs aqms_logger)
         that should be removed;
         makes the folder holding the logger and nssm.exe (C:\aqms) changeable by
         administrators only, since the service runs its programs as SYSTEM
      2. creates .venv if missing (refusing the Microsoft Store Python, which a service cannot
         run) and installs requirements.txt
      3. checks that config.yaml loads (devices, secrets from .env)
      4. installs or updates the AQMS-Logger service with the settings in deploy\nssm.md:
         delayed automatic start, restart after any exit, rotated log file, graceful Ctrl+C
         stop, Windows recovery actions
      5. starts it, waits until it stores a new minute, and prints the health check

    Exit code 0: installed and the health check is OK. 1: installed, but something needs
    attention (shown). 2: stopped before installing (the reason is shown).

.PARAMETER LoggerDir
    The logger folder. Default: two levels above this script (C:\aqms\logger).
.PARAMETER Nssm
    nssm.exe. Default: nssm.exe next to the logger folder (C:\aqms\nssm.exe); never from PATH.
.PARAMETER Python
    python.exe used to create .venv when it does not exist. Default: the py launcher (py -3).
#>
[CmdletBinding()]
param(
    [string]$LoggerDir = '',
    [string]$Nssm = '',
    [string]$Python = '',
    [string]$ServiceName = 'AQMS-Logger',
    [int]$VerifySeconds = 180
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

# NSSM 2.24 (the last "release") may fail to start services on Windows 10 1703+ / Server 2016+;
# nssm.cc recommends the 2.24-101 pre-release or newer.
$MinNssm = [version]'2.24.101'

function Write-Step([string]$Text) { Write-Host ''; Write-Host "== $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text) { Write-Host "   ok    $Text" -ForegroundColor Green }
function Write-Note([string]$Text) { Write-Host "   NOTE  $Text" -ForegroundColor Yellow }

function Exit-NotInstalled([string]$Text) {
    Write-Host ''
    Write-Host "NOT INSTALLED: $Text" -ForegroundColor Red
    exit 2
}

function Invoke-Native([string]$Exe, [string[]]$Arguments = @()) {
    # Run a program, return its exit code and output. Windows PowerShell 5.1 turns stderr
    # lines into errors under ErrorAction Stop, and NSSM may write UTF-16 (NUL bytes).
    $saved = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & $Exe @Arguments 2>&1 | ForEach-Object { "$_" }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $saved
    }
    $text = ((@($out) -join "`n") -replace "`0", '').Trim()
    [pscustomobject]@{ Code = $code; Text = $text }
}

function Test-Administrator {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-NssmVersion([string]$Exe) {
    # Run alone, NSSM prints its usage: "Version 2.24-101-g897c7ad 64-bit, 2017-04-26"
    $r = Invoke-Native $Exe @()
    if ($r.Text -match 'Version\s+(\d+)\.(\d+)(?:-(\d+))?') {
        $build = 0
        if ($Matches[3]) { $build = [int]$Matches[3] }
        return [version]('{0}.{1}.{2}' -f $Matches[1], $Matches[2], $build)
    }
    return $null
}

function Get-OtherLoggers([int]$ServicePid) {
    # python.exe processes running aqms_logger.main that do not belong to the service (a venv's
    # python.exe starts the real interpreter as a child, so walk up the parents)
    $all = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'")
    $byPid = @{}
    foreach ($p in $all) { $byPid[[int]$p.ProcessId] = $p }
    foreach ($p in $all) {
        if (-not $p.CommandLine -or $p.CommandLine -notmatch 'aqms_logger\.main') { continue }
        $ofService = $false
        $cur = $p
        for ($i = 0; $i -lt 5 -and $cur; $i++) {
            if ($ServicePid -gt 0 -and [int]$cur.ParentProcessId -eq $ServicePid) { $ofService = $true; break }
            $cur = $byPid[[int]$cur.ParentProcessId]
        }
        if (-not $ofService) { $p }
    }
}

function Get-ScriptText([string]$Text) {
    # A shortcut, task or Run entry often starts the logger through a .bat (.cmd, .ps1, .vbs)
    # file: the text of the script files that a command line names
    $out = ''
    foreach ($m in [regex]::Matches($Text, '[A-Za-z]:\\[^"<>|*?:\r\n]*?\.(bat|cmd|ps1|vbs)\b')) {
        try { $out += ' ' + (Get-Content -LiteralPath $m.Value -Raw -ErrorAction Stop) } catch { }
    }
    $out
}

function Find-OldStarters {
    # Other ways the logger may be started (the old system used an auto-login + Startup hack).
    # Only entries that run aqms_logger count: other AQMS programs on the PC (such as the old
    # system's collectors or a shortcut that opens its HMI page) are not this logger.
    $found = @()
    $dirs = @(Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\StartUp')
    $users = Split-Path $env:PUBLIC -Parent
    foreach ($u in @(Get-ChildItem -LiteralPath $users -Directory -ErrorAction SilentlyContinue)) {
        $dirs += Join-Path $u.FullName 'AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup'
    }
    $shell = New-Object -ComObject WScript.Shell
    foreach ($d in $dirs) {
        if (-not (Test-Path -LiteralPath $d)) { continue }
        foreach ($f in @(Get-ChildItem -LiteralPath $d -File -ErrorAction SilentlyContinue)) {
            $text = $f.Name
            if ($f.Extension -eq '.lnk') {
                $link = $shell.CreateShortcut($f.FullName)
                $text += ' ' + $link.TargetPath + ' ' + $link.Arguments + ' ' + $link.WorkingDirectory
            } elseif ($f.Extension -match '^\.(bat|cmd|ps1|vbs)$') {
                $text += ' ' + (Get-Content -LiteralPath $f.FullName -Raw -ErrorAction SilentlyContinue)
            }
            if (($text + (Get-ScriptText $text)) -match 'aqms_logger') { $found += "Startup folder: $($f.FullName)" }
        }
    }
    foreach ($t in @(Get-ScheduledTask -ErrorAction SilentlyContinue)) {
        if ($t.TaskPath -like '\Microsoft\*') { continue }
        $text = $t.Actions | Format-List * | Out-String -Width 4096
        if (($text + (Get-ScriptText $text)) -match 'aqms_logger') {
            $found += "Scheduled task: $($t.TaskPath)$($t.TaskName) ($($t.State))"
        }
    }
    $runKeys = @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run',
                 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run',
                 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run')
    foreach ($key in $runKeys) {
        $item = Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue
        if (-not $item) { continue }
        foreach ($p in $item.PSObject.Properties) {
            if ($p.Name -like 'PS*') { continue }
            $text = "$($p.Name) $($p.Value)"
            if (($text + (Get-ScriptText $text)) -match 'aqms_logger') { $found += "Run entry: $key\$($p.Name)" }
        }
    }
    $found
}

# well-known SIDs, so this also works on a Windows that is not in English
$SidAdmins = '*S-1-5-32-544'
$SidSystem = '*S-1-5-18'
$SidUsers = '*S-1-5-32-545'

function Invoke-Icacls([string[]]$Arguments) {
    $r = Invoke-Native 'icacls.exe' $Arguments
    if ($r.Code -ne 0) { Exit-NotInstalled "icacls $($Arguments -join ' ') failed: $($r.Text)" }
}

function Protect-Folder([string]$Path) {
    # The service runs this folder's programs and code as SYSTEM, so only administrators may
    # change them: a folder made at the root of C: lets every user modify it by default.
    # Owner Administrators; Administrators + SYSTEM full control; Users read and run.
    Invoke-Icacls @($Path, '/setowner', $SidAdmins, '/T', '/C', '/Q')
    Invoke-Icacls @($Path, '/reset', '/Q')
    Invoke-Icacls @($Path, '/inheritance:r', '/grant:r', "$($SidAdmins):(OI)(CI)F",
                    "$($SidSystem):(OI)(CI)F", "$($SidUsers):(OI)(CI)RX", '/Q')
    Invoke-Icacls @((Join-Path $Path '*'), '/reset', '/T', '/C', '/Q')   # all below inherit it
}

function Protect-File([string]$Path) {
    # Administrators + SYSTEM only (secrets, and the lock that another user must not hold)
    if (-not (Test-Path -LiteralPath $Path)) { New-Item -ItemType File -Path $Path | Out-Null }
    Invoke-Icacls @($Path, '/inheritance:r', '/grant:r', "$($SidAdmins):F", "$($SidSystem):F", '/Q')
}

function Get-LastMinute {
    # newest stored minute (ISO UTC text, sorts as text), '' if none
    $r = Invoke-Native $script:VenvPython @('-m', 'aqms_logger.status', '--config', 'config.yaml',
                                            '--last-minute')
    if ($r.Code -eq 0) { return $r.Text }
    return ''
}

# --- 1. the PC ---------------------------------------------------------------------------
Write-Step 'Checking the PC'
if (-not (Test-Administrator)) {
    Exit-NotInstalled 'run this from Command Prompt or PowerShell opened with "Run as administrator".'
}
if (-not $LoggerDir) { $LoggerDir = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent }
if (-not (Test-Path -LiteralPath $LoggerDir -PathType Container)) {
    Exit-NotInstalled "logger folder $LoggerDir not found."
}
$LoggerDir = (Resolve-Path -LiteralPath $LoggerDir).Path.TrimEnd('\')
Write-Ok "logger folder $LoggerDir"
if ($LoggerDir -match '\\OneDrive') {
    Exit-NotInstalled ("$LoggerDir is inside OneDrive, which would sync .env (secrets) and the " +
                       'database to the cloud. Copy the logger folder to C:\aqms\logger and run the copy.')
}
foreach ($f in @('aqms_logger\main.py', 'requirements.txt')) {
    if (-not (Test-Path -LiteralPath (Join-Path $LoggerDir $f))) {
        Exit-NotInstalled "$LoggerDir\$f missing: is this the logger folder?"
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $LoggerDir 'config.yaml'))) {
    Exit-NotInstalled ("$LoggerDir\config.yaml missing: copy config.example.yaml to config.yaml " +
                       'and fill in station_id and the instruments (secrets go in .env).')
}
if (-not (Test-Path -LiteralPath (Join-Path $LoggerDir '.env'))) {
    Write-Note '.env not found: fine only if config.yaml uses no ${...} secrets.'
}

if ($Nssm) {
    if (-not (Test-Path -LiteralPath $Nssm -PathType Leaf)) { Exit-NotInstalled "$Nssm not found." }
} else {
    # not from PATH: the service would run as SYSTEM whatever nssm.exe is found first there
    $nextTo = Join-Path (Split-Path $LoggerDir -Parent) 'nssm.exe'
    if (Test-Path -LiteralPath $nextTo -PathType Leaf) { $Nssm = $nextTo }
    else {
        Exit-NotInstalled ("nssm.exe not found. Download NSSM 2.24-101 or newer from " +
                           "https://nssm.cc/download (pre-release builds), copy win64\nssm.exe to $nextTo.")
    }
}
$Nssm = (Resolve-Path -LiteralPath $Nssm).Path

# Lock down the folder holding the logger and nssm.exe before running anything from it
$AqmsDir = Split-Path $LoggerDir -Parent
$protected = @($env:windir, $env:ProgramFiles, ${env:ProgramFiles(x86)}) | Where-Object { $_ }
if ($AqmsDir.Length -le 3 -or $AqmsDir -like "$env:SystemDrive\Users*" -or
        @($protected | Where-Object { $AqmsDir -like "$_*" }).Count -gt 0) {
    Exit-NotInstalled ("put the logger in a folder of its own, C:\aqms\logger (with nssm.exe in C:\aqms): " +
                       "$AqmsDir gets administrator-only write access, which must not hit a drive, " +
                       'a user profile or a Windows folder.')
}
$nssmDir = Split-Path $Nssm -Parent
$nssmSafe = ($nssmDir -eq $AqmsDir) -or ($nssmDir -like "$AqmsDir\*") -or
            (@($protected | Where-Object { $nssmDir -like "$_*" }).Count -gt 0)
if (-not $nssmSafe) {
    Exit-NotInstalled "copy nssm.exe to $AqmsDir\nssm.exe (a folder only administrators can change) and run this again."
}
Protect-Folder $AqmsDir
Write-Ok "${AqmsDir}: only administrators can change it (owner Administrators, Users read only)"

$nssmVersion = Get-NssmVersion $Nssm
if ($null -eq $nssmVersion) {
    Write-Note "could not read the version of $Nssm - make sure it is 2.24-101 or newer."
} elseif ($nssmVersion -lt $MinNssm) {
    Exit-NotInstalled ("$Nssm is version $nssmVersion. NSSM 2.24 may fail to start services on " +
                       'Windows 10 / Server 2016 and newer: download 2.24-101 or newer from ' +
                       'https://nssm.cc/download (pre-release builds) and replace it.')
} else {
    Write-Ok "NSSM $nssmVersion ($Nssm)"
}

$existing = Get-CimInstance Win32_Service -Filter "Name = '$ServiceName'"
$servicePid = 0
if ($existing) {
    if ($existing.PathName.IndexOf($Nssm, [StringComparison]::OrdinalIgnoreCase) -lt 0) {
        Exit-NotInstalled ("service $ServiceName exists but does not run $Nssm (it runs " +
                           "$($existing.PathName)). Remove it first with uninstall-service.ps1, then run this again.")
    }
    $servicePid = [int]$existing.ProcessId
    Write-Ok "service $ServiceName exists ($($existing.State)); it will be updated"
} else {
    Write-Ok "service $ServiceName not installed yet; it will be installed"
}

$others = @(Get-OtherLoggers $servicePid)
if ($others.Count -gt 0) {
    foreach ($p in $others) { Write-Host "   pid $($p.ProcessId): $($p.CommandLine)" }
    $ids = ($others | ForEach-Object { $_.ProcessId }) -join ','
    Exit-NotInstalled ('the logger is already running outside the service (above). Close its window ' +
                       "(Ctrl+C), or stop it from an administrator PowerShell: Stop-Process -Id $ids")
}
$starters = @(Find-OldStarters)
foreach ($s in $starters) {
    Write-Note "$s - this also starts the logger: remove it, the service replaces it."
}
$winlogon = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon' `
                             -ErrorAction SilentlyContinue
if ($winlogon -and $winlogon.PSObject.Properties['AutoAdminLogon'] -and $winlogon.AutoAdminLogon -eq '1') {
    Write-Note 'Windows logs in automatically (AutoAdminLogon). The service does not need it.'
}

# --- 2. Python ---------------------------------------------------------------------------
Write-Step 'Python environment'
$script:VenvPython = Join-Path $LoggerDir '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $script:VenvPython)) {
    if ($Python) { $base = @($Python) }
    elseif (Test-Path -LiteralPath (Join-Path $env:windir 'py.exe')) {
        $base = @((Join-Path $env:windir 'py.exe'), '-3')     # the all-users launcher
    }
    else {
        Exit-NotInstalled ('no .venv and no Python found. Install Python 3 from python.org with ' +
                           '"Install for all users" (not the Microsoft Store), or pass -Python <python.exe>.')
    }
    $venvArgs = @($base | Select-Object -Skip 1) + @('-m', 'venv', (Join-Path $LoggerDir '.venv'))
    $r = Invoke-Native $base[0] $venvArgs
    if ($r.Code -ne 0 -or -not (Test-Path -LiteralPath $script:VenvPython)) {
        Exit-NotInstalled "could not create .venv: $($r.Text)"
    }
    Write-Ok 'created .venv'
}
$baseHome = ''
$venvCfg = Join-Path $LoggerDir '.venv\pyvenv.cfg'
if (Test-Path -LiteralPath $venvCfg) {
    foreach ($line in Get-Content -LiteralPath $venvCfg) {
        if ($line -match '^\s*home\s*=\s*(.+?)\s*$') { $baseHome = $Matches[1] }
    }
}
if ($baseHome -match '\\WindowsApps\\') {
    Exit-NotInstalled (".venv was made from the Microsoft Store Python ($baseHome), which a Windows " +
                       'service cannot run. Install Python from python.org with "Install for all users", ' +
                       "delete $LoggerDir\.venv and run this again.")
}
if ($baseHome -like "$env:SystemDrive\Users\*") {
    Write-Note ("Python is installed for one user only ($baseHome). The service runs it as SYSTEM, " +
                'so that user, or a program they run, can change what runs as SYSTEM, and the service ' +
                'breaks if they remove or upgrade Python. Safer: install Python from python.org with ' +
                '"Install for all users", delete .venv and run this again with -Python and the path ' +
                'of that python.exe (C:\Program Files\Python3xx\python.exe).')
}
$r = Invoke-Native $script:VenvPython @('-m', 'pip', 'install', '--disable-pip-version-check',
                                        '--quiet', '-r', (Join-Path $LoggerDir 'requirements.txt'))
if ($r.Code -ne 0) {
    Write-Host $r.Text
    Exit-NotInstalled ('pip install -r requirements.txt failed (above). It needs internet access to ' +
                       'pypi.org, and the service stopped first (net stop AQMS-Logger) when updating.')
}
Write-Ok "requirements installed ($script:VenvPython)"

# --- 3. config -----------------------------------------------------------------------------
Write-Step 'Configuration'
Push-Location -LiteralPath $LoggerDir
try {
    # no double quotes in arguments: Windows PowerShell 5.1 drops them when calling a program
    $check = 'from aqms_logger.config import load_config; c = load_config(''config.yaml''); ' +
             'print(c.station_id, len(c.devices), c.sqlite_path)'
    $r = Invoke-Native $script:VenvPython @('-c', $check)
    if ($r.Code -ne 0) {
        Write-Host $r.Text
        Exit-NotInstalled 'config.yaml does not load (above): fix config.yaml / .env and run this again.'
    }
    $station, $devices, $db = $r.Text.Split(' ')
    Write-Ok "station $station, $devices instrument(s), database $db"
    # secrets and the single-instance lock: administrators and SYSTEM only (another user
    # holding the lock would keep the service from starting)
    $dbPath = $db
    if (-not [IO.Path]::IsPathRooted($dbPath)) { $dbPath = Join-Path $LoggerDir $dbPath }
    if (Test-Path -LiteralPath (Join-Path $LoggerDir '.env')) { Protect-File (Join-Path $LoggerDir '.env') }
    Protect-File "$dbPath.lock"
    Write-Ok '.env and the logger lock: administrators and SYSTEM only'

    # --- 4. service ------------------------------------------------------------------------
    Write-Step "Service $ServiceName"
    if ($existing -and $existing.State -ne 'Stopped') {
        Write-Host '   stopping it (graceful, up to ~20 s) ...'
        Stop-Service -Name $ServiceName
        (Get-Service -Name $ServiceName).WaitForStatus('Stopped', [TimeSpan]::FromSeconds(60))
    }
    if (-not $existing) {
        $r = Invoke-Native $Nssm @('install', $ServiceName, $script:VenvPython)
        if ($r.Code -ne 0) { Exit-NotInstalled "nssm install failed: $($r.Text)" }
    }
    $logFile = Join-Path $LoggerDir 'logs\logger.log'
    New-Item -ItemType Directory -Force -Path (Join-Path $LoggerDir 'logs') | Out-Null
    $settings = @(
        @('Application', $script:VenvPython),
        @('AppParameters', '-m aqms_logger.main --config config.yaml'),
        @('AppDirectory', $LoggerDir),
        @('DisplayName', 'AQMS Station Logger'),
        @('Description', 'Fidas / FPI / GC -> SQLite -> MQTT'),
        @('ObjectName', 'LocalSystem'),
        @('Start', 'SERVICE_DELAYED_AUTO_START'),
        @('AppExit', 'Default', 'Restart'),
        @('AppRestartDelay', '10000'),
        @('AppStopMethodConsole', '10000'),
        @('AppStdout', $logFile),
        @('AppStderr', $logFile),
        @('AppRotateFiles', '1'),
        @('AppRotateOnline', '1'),
        @('AppRotateBytes', '10485760'),
        @('AppEnvironmentExtra', 'PYTHONUTF8=1')
    )
    foreach ($s in $settings) {
        $r = Invoke-Native $Nssm (@('set', $ServiceName) + $s)
        if ($r.Code -ne 0) {
            Write-Host ''
            Write-Host "FAILED: nssm set $ServiceName $($s -join ' '): $($r.Text)" -ForegroundColor Red
            exit 1
        }
    }
    $r = Invoke-Native 'sc.exe' @('failure', $ServiceName, 'reset=', '86400', 'actions=',
                                  'restart/60000/restart/60000/restart/60000')
    if ($r.Code -ne 0) { Write-Note "sc failure (recovery actions) not set: $($r.Text)" }
    Write-Ok 'starts at boot (delayed), restarts after any exit, log logs\logger.log (rotated at 10 MB)'

    # --- 5. start and verify ---------------------------------------------------------------
    Write-Step 'Starting and checking'
    $before = Get-LastMinute
    Start-Service -Name $ServiceName
    Write-Ok "started; waiting for it to store a new minute (up to $VerifySeconds s) ..."
    $deadline = (Get-Date).AddSeconds($VerifySeconds)
    $stored = ''
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 10
        if ((Get-Service -Name $ServiceName).Status -ne 'Running') { break }
        $now = Get-LastMinute
        if ($now -and $now -gt $before) { $stored = $now; break }
    }
    if (-not $stored) {
        Write-Host ''
        Write-Host "INSTALLED, BUT the logger stored no new minute (service: $((Get-Service -Name $ServiceName).Status))." -ForegroundColor Red
        Write-Host "Last lines of $logFile :"
        if (Test-Path -LiteralPath $logFile) { Get-Content -LiteralPath $logFile -Tail 25 -Encoding UTF8 }
        exit 1
    }
    Write-Ok "stored minute $stored"
    Write-Host ''
    & $script:VenvPython -m aqms_logger.status --config config.yaml --service $ServiceName
    $health = $LASTEXITCODE
} finally {
    Pop-Location
}

Write-Host ''
Write-Host 'Installed. Now test it like a power cut: restart the PC and do NOT log in. After ~5 minutes' -ForegroundColor Green
Write-Host 'the dashboard should show new data. Then log in and check (Command Prompt as administrator):' -ForegroundColor Green
Write-Host "  cd $LoggerDir"
Write-Host '  .venv\Scripts\python -m aqms_logger.status --config config.yaml'
if ($health -ne 0) { exit 1 }
exit 0
