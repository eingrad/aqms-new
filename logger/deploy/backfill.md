# Filling gaps on the server from the logger's database

The station logger keeps every minute in its own SQLite database for `retention_days`
(default 30) after sending it. When the server is missing minutes that the logger still has,
three steps find them and send them again:

1. **Server**: list the minutes the server is missing (`ingest/tools/missing_minutes.sql`).
2. **Station PC**: check which of them the logger has, then send them
   (`python -m aqms_logger.backfill`).
3. **Server**: check that the gaps are gone and recalculate the hourly averages
   (`ingest/tools/refresh_hourly.sql`).

Nothing in the logger's database is changed, the logger service keeps running, and every step
is safe to repeat: a minute sent twice is still stored once on the server.

## 1. Server: list the missing minutes

On the server, in the repository's `server/` folder (where `docker-compose.yml` is), after
`git pull`:
```bash
docker exec -i aqms-db psql -U aqms_ingest -d aqms -v station=TNBJ-AQMS1 < ../ingest/tools/missing_minutes.sql
```
`station` is the `station_id` in the logger's `config.yaml`. It looks back 30 days; add for
example `-v days=7` to look back less. Older gaps cannot be filled anyway (see Notes).

It prints a summary, then one line per gap, oldest first, with times in UTC (for the tool) and
in Malaysia time (MYT):
```
  station   |     from_myt     |      to_myt      | minutes_checked | minutes_stored | minutes_missing
------------+------------------+------------------+-----------------+----------------+-----------------
 TNBJ-AQMS1 | 2026-11-21 11:45 | 2026-12-21 11:44 |           43200 |          42839 |             361
(1 row)

  first_missing_utc   |   last_missing_utc   | minutes |     from_myt     |      to_myt
----------------------+----------------------+---------+------------------+------------------
 2026-12-19T13:45:00Z | 2026-12-19T14:14:00Z |      30 | 2026-12-19 21:45 | 2026-12-19 22:14
 2026-12-19T21:45:00Z | 2026-12-19T23:44:00Z |     120 | 2026-12-20 05:45 | 2026-12-20 07:44
 2026-12-20T07:45:00Z | 2026-12-20T07:45:00Z |       1 | 2026-12-20 15:45 | 2026-12-20 15:45
 2026-12-20T17:45:00Z | 2026-12-20T17:54:00Z |      10 | 2026-12-21 01:45 | 2026-12-21 01:54
 2026-12-20T22:45:00Z | 2026-12-21T02:04:00Z |     200 | 2026-12-21 06:45 | 2026-12-21 10:04
(5 rows)
```
Copy the **whole output** into Notepad on the station PC and save it as `gaps.txt` on the
Desktop. Or add `> gaps.txt` at the end of the command and copy that file to the station PC.
The tool only reads the lines with `...Z` times and ignores the rest.

## 2. Station PC: check, then send

The station needs this version of the logger code. In a Command Prompt opened with **Run as
administrator**, `cd /d C:\aqms` (the repository folder) and `git pull`. Without git, copy the
repository's new `logger\` folder over the old one: `config.yaml`, `.env` and the database
are not in the repository, so they stay. Updating while the service runs is fine: the service
keeps running the code it started with.

**Check.** In the administrator Command Prompt, in the logger folder. This only reads:
```
cd /d C:\aqms\logger
.venv\Scripts\python -m aqms_logger.backfill %USERPROFILE%\Desktop\gaps.txt --config config.yaml
```
If it says it cannot read the file and the Desktop is kept in OneDrive, the file is
`%USERPROFILE%\OneDrive\Desktop\gaps.txt`.
For each gap it shows what the logger has for the missing minutes, in the PC's local time:
```
Missing on the server (local time)     minutes  to send  no values  waiting  not in logger
2026-12-19 21:45 to 2026-12-19 22:14        30        0          0        0             30
2026-12-20 05:45 to 2026-12-20 07:44       120      120          0        0              0
2026-12-20 15:45                             1        0          1        0              0
2026-12-21 01:45 to 2026-12-21 01:54        10        5          2        0              3
2026-12-21 06:45 to 2026-12-21 10:04       200      196          0        4              0
Total                                      361      321          3        4             33
```

| column | meaning | what to do |
|---|---|---|
| to send | the logger has these minutes | send them (below) |
| no values | the logger stored the minute, but no instrument answered | nothing: the server keeps no row for a minute without values, so it stays in the list |
| waiting | the logger has not sent these yet (internet down?) | nothing: the service sends them by itself |
| not in logger | the logger was not running then (PC off, power cut), or the minute is older than the logger keeps | cannot be filled from the logger |

**Send.** The same command with `--send` at the end:
```
.venv\Scripts\python -m aqms_logger.backfill %USERPROFILE%\Desktop\gaps.txt --config config.yaml --send
```
- It sends the "to send" minutes, oldest first, at most 20 a second (`--rate 5` for fewer).
  It uses a broker connection of its own (client id `<client_id>-backfill`), so the logger
  service keeps running and sending the live minutes. The station's online/offline flag is not
  touched.
- It prints progress. At the end it prints `DONE: N minutes sent` and the `days` to use in
  step 3.
- While it runs, the dashboard's live values can show the old minutes being sent. They are the
  current ones again within a minute after it ends. The watchdog does not alert on them.
- Ctrl+C stops it at any point and says how many minutes were sent. Sending again is safe.
- Exit code 0: done. 1: not everything was sent (no connection, Ctrl+C). 2: the config, the
  database or the gap list can't be read.

## 3. Server: check and recalculate the hourly averages

Run the query of step 1 again. The minutes sent are no longer listed. What is left are the
"no values" and "not in logger" minutes, and "waiting" minutes the service has not sent yet.

If minutes that were sent are still listed, the server did not store them. Check that
`aqms-ingest` is running (`docker ps`) and look at its log (`docker logs --since 1h aqms-ingest`),
then do steps 1 and 2 again.

The hourly averages (`readings_hourly`) are recalculated automatically only for the last 3
hours. Recalculate the days that were filled, with the `days` that step 2 printed:
```bash
docker exec -i aqms-db psql -U aqms_ingest -d aqms -v days=21 < ../ingest/tools/refresh_hourly.sql
```
It prints `CALL`. Running it again does no harm.

## Notes
- **How far back.** The logger deletes a minute once it has been sent and is older than
  `retention_days` (config.yaml, default 30). To be able to fill older gaps, raise
  `retention_days` and restart the service. The database grows in proportion: `aqms_logger.db`
  holds 30 days now.
- **Why minutes go missing although the logger sent them.** The logger counts a minute as sent
  once the broker (`aqms-mqtt`) has accepted it. The broker passes it straight on to the ingest
  and keeps nothing for it. If the ingest is not connected at that moment (restart, update,
  server reboot), or cannot write to the database, the minute never reaches the server.
