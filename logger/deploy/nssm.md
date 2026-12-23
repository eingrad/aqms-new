# Running the logger as a Windows service (NSSM)

The station PC is Windows, so the logger runs as a Windows service with
[NSSM](https://nssm.cc/) (no auto-login desktop hack like the old system):

- starts at boot **without anyone logging in**
- restarts by itself if the logger crashes or exits
- keeps running when a user logs off
- comes back by itself after Windows Update reboots and power cuts (with section 4)

Is it installed? In Command Prompt:
```
sc qc AQMS-Logger
```
`START_TYPE : 2 AUTO_START (DELAYED)` means installed and starting at boot.
`OpenService FAILED 1060` means not installed: nothing starts the logger after a reboot.

## 1. Prepare (once)
- **Python 3** from python.org, installed with **Install for all users**. Not the
  Microsoft Store Python: a Windows service cannot run it.
- Copy the repository's `logger\` folder to **`C:\aqms\logger\`** (outside OneDrive), then
  in it: `copy config.example.yaml config.yaml` (station_id, instrument IPs) and
  `copy .env.example .env` (the real MQTT password).
- **NSSM 2.24-101 or newer**: from https://nssm.cc/download take a *pre-release* build and
  copy its `win64\nssm.exe` to `C:\aqms\nssm.exe`. Not the 2.24 release: on Windows 10
  (1703 and later) and Server 2016 and newer it may fail to start services.
- Close any logger running in a console window (Ctrl+C in that window).

## 2. Install or update the service
In Command Prompt or PowerShell opened with **Run as administrator**:
```
powershell -NoProfile -ExecutionPolicy Bypass -File C:\aqms\logger\deploy\windows\install-service.ps1
```
[`install-service.ps1`](windows/install-service.ps1) checks the PC, creates `.venv` if needed
and installs `requirements.txt`, checks that `config.yaml` loads, installs (or updates) the
`AQMS-Logger` service with the settings below, starts it, waits until it stores a new minute,
and ends with the health check. Exit code 0 = installed and healthy, 1 = installed but something
needs attention (shown), 2 = stopped before installing (the reason is shown).

It stops before installing, and says what to do, if: it is not run as administrator, the
folder is inside OneDrive, `config.yaml` is missing or does not load, NSSM is older than
2.24-101, `.venv` was made from the Microsoft Store Python, or the logger is already running
outside the service. It also lists any old way of starting the logger it finds (Startup
folder, scheduled task, Run key in the registry): remove those, the service replaces them.

Run it again whenever you like: it is also how to update (below) and how to repair the
settings.

### What it sets
| Setting | Value | Why |
|---|---|---|
| Start | Automatic (delayed) | starts at boot, about 2 min after Windows, once the network is up |
| Account | LocalSystem | reaches the LAN analyzers and the internet; no password to expire |
| Application / AppDirectory | `.venv\Scripts\python.exe` in `C:\aqms\logger` | |
| AppParameters | `-m aqms_logger.main --config config.yaml` | relative to AppDirectory |
| AppExit, AppRestartDelay | Restart, 10 s | restarts after any exit or crash |
| AppStopMethodConsole | 10 s | Ctrl+C first: the logger closes the analyzers and SQLite and tells the watchdog "logger stopped" |
| AppStdout, AppStderr | `logs\logger.log`, rotated at 10 MB | one log, never fills the disk |
| AppEnvironmentExtra | `PYTHONUTF8=1` | UTF-8 log lines |
| `sc failure` | restart after 60 s (3 times, counter reset daily) | if NSSM itself dies |
| Permissions on `C:\aqms` | owner Administrators; Administrators + SYSTEM full control; Users read only | the service runs `nssm.exe`, Python and the logger code from here as SYSTEM: a folder made at the root of C: lets every user change it, which would let any user run code as SYSTEM |
| Permissions on `.env` and `<database>.lock` | Administrators + SYSTEM only | the MQTT password; and no other user can hold the lock that keeps the service from starting |

View or change them by hand: `C:\aqms\nssm.exe edit AQMS-Logger`.

## 3. Acceptance test (once, after installing)
Health check at any time (read only, safe while the logger runs), from a Command Prompt
opened **as administrator** (it reads `.env`, which only administrators can):
```
cd C:\aqms\logger
.venv\Scripts\python -m aqms_logger.status --config config.yaml
```
One screen with the service state and whether it starts at boot, the age of the last stored
minute, the rows still waiting for the server, and per instrument OK / CALIBRATING /
NO ANSWER with its values. It ends with `RESULT: OK` or a list of what needs attention
(exit code 0 / 1).

Then test the cases it exists for, and write down the result:

| Test | Expected |
|---|---|
| Restart the PC and **do not log in** | the dashboard gets data again within ~5 min |
| Task Manager > Details > end `python.exe` (the logger) | a new "AQMS logger ... starting" line in the log within ~15 s |
| Unplug the network cable, restart the PC, wait 10 min, plug it back | "Waiting to send to server" goes back to 0; no gap on the dashboard |
| Switch the PC off at the wall, wait, switch on | the PC starts by itself (section 4) and the logger runs |
| Start a second copy in a console window | it refuses: "another AQMS logger is already running" |
| `net stop AQMS-Logger`, then `net start AQMS-Logger` | the watchdog reports "logger stopped" (not "connection lost"), then online |

Watch the log live (PowerShell):
```
Get-Content C:\aqms\logger\logs\logger.log -Wait -Tail 20
```
Alerts by Telegram / email when the station or an instrument stops: the server's
`aqms-watchdog` ([../../watchdog/README.md](../../watchdog/README.md)).

## 4. The PC itself must come back after a power cut
A service only starts if Windows starts. On the station PC:
- **BIOS / UEFI**: set *Restore on AC Power Loss* (also called *AC Recovery* /
  *After Power Failure*) to **Power On**. Without this the PC stays off after a blackout.
- **Never sleep or hibernate** (Command Prompt as Administrator):
  ```
  powercfg /change standby-timeout-ac 0
  powercfg /change hibernate-timeout-ac 0
  ```
- **The right time**: every minute is stamped with the PC clock. Keep Windows time sync on
  (Command Prompt as Administrator), then check `Last Successful Sync Time`:
  ```
  sc config w32time start= auto
  net start w32time
  w32tm /config /manualpeerlist:"time.windows.com,0x9 pool.ntp.org,0x9" /syncfromflags:manual /update
  w32tm /resync
  w32tm /query /status
  ```
  If the clock is wrong after a power cut (flat clock battery on the mainboard), the logger
  stores nothing until it is right and logs an ERROR about the PC clock: set the time and
  replace the battery.
- A UPS is recommended; the SQLite buffer resends anything missed once MQTT is back.

## Updating the logger code
```
net stop AQMS-Logger
```
Copy the new code over `C:\aqms\logger\` (keep `config.yaml`, `.env`, the `.db` files and
`logs\`), then run `install-service.ps1` again (section 2): it installs new requirements,
starts the service and checks it.

## Day-to-day
```
net stop AQMS-Logger                       # stop (graceful)
net start AQMS-Logger                      # start
C:\aqms\nssm.exe restart AQMS-Logger       # after editing config.yaml or .env
C:\aqms\nssm.exe edit AQMS-Logger          # GUI to view / change the settings above
```
Remove the service (keeps the folder, data and logs):
```
powershell -NoProfile -ExecutionPolicy Bypass -File C:\aqms\logger\deploy\windows\uninstall-service.ps1
```

## How long the instruments take to answer
The logger times every read. About ten minutes after it starts, then once an hour and when it
stops, `logs\logger.log` gets one line for the whole round and one per instrument:
```
read times, last 60 min: a round of all instruments took avg 420 ms, slowest 1850 ms; longer than the 5 s sample interval: 0 of 720 rounds
read times: fidas avg 38 ms, slowest 210 ms (720 reads)
read times: fpi_o3 avg 85 ms, slowest 310 ms (718 reads); without data: 2 reads, slowest 1503 ms
```
Show the latest summary (PowerShell; `-Last 7` = the round line plus six instruments):
```
Select-String -Path C:\aqms\logger\logs\*.log -Pattern 'read times' | Select-Object -Last 7 | ForEach-Object Line
```
- A round reads every instrument once and has to fit well inside `sample_interval_seconds`
  (5 s). When one takes longer, the next sample starts at once and that minute gets fewer
  samples; the instrument lines show which one is slow.
- avg and slowest count the reads that got an answer. "without data" counts reads that got
  none: no answer within the instrument's `timeout`, or a gas analyzer or the GC being left
  alone for `retry_seconds` after a failure (those take almost no time).

## Notes
- Only administrators can change `C:\aqms` after the installer has run (it sets this), so
  copy new code and edit `config.yaml` / `.env` as administrator. The installer takes
  `nssm.exe` only from `C:\aqms` (or `-Nssm`), never from PATH, and refuses a logger folder
  directly on a drive, in a user profile or in a Windows folder.
- Keep `C:\aqms\logger\` **outside** OneDrive so `.env`, `config.yaml`, and the SQLite
  buffer are not synced to the cloud.
- One logger per database: a second copy (for example a commissioning spot read with
  `--once` while the service runs) waits 5 s and exits with "another AQMS logger is already
  running". Stop the service first (`net stop AQMS-Logger`) and start it again afterwards.
