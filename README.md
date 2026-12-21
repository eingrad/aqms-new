# AQMS-New — Modbus/Fidas → Local Logger → MQTT → TimescaleDB

Replacement data pipeline for the TNBJ air-quality station. Instruments are read digitally
(no more 4–20 mA), buffered locally, and streamed to a server over MQTT.

```
 Fidas 200 ──────────── Modbus-TCP :502 ─────────────────┐
 Synspec Alpha 115 GC (CH4/NMHC) ── Modbus-TCP :9882 ────┤
                                                         ▼
 FPI AQMS-300/400/500/600 ─► AQMS-Plus DAS ─► MySQL ─(A) read ─┐   (phase 5)
                             (Windows)        └─(B) HJ212 push ─┤
                                                                ▼
        ┌──────── STATION LOGGER (Python) ────────┐  MQTT/TLS   ┌─── SERVER ───┐
        │ collect → SQLite (#1) → publish JSON     │  QoS1 :8883 │ ingest       │
        │ → MQTT ; store-and-forward buffer        │ ──────────► │ → TimescaleDB│
        └──────────────────────────────────────────┘             │ → hourly agg │
                                                                  └──────────────┘
```

## Two components
- **`logger/`** — runs at the station. Polls devices every minute, writes a local SQLite copy
  (storage #1), publishes each reading to MQTT with store-and-forward (nothing lost if the link drops).
- **`ingest/`** — runs on the server. Subscribes to MQTT and upserts into TimescaleDB (storage #2),
  which computes hourly averages via a continuous aggregate.
- **`watchdog/`** — runs on the server. Watches the same MQTT feed and sends Telegram / email
  alerts when the station or one of its instruments stops sending, and when it recovers.

## Status (build phases)
- [x] 1 — scaffold, config, models, SQLite storage
- [x] 2 — Modbus-TCP adapter + decoder, Fidas 200 map
- [x] 3 — MQTT publisher, server ingest, TimescaleDB schema
- [x] 4 — store-and-forward + backfill
- [x] 5 — FPI gas analyzers (AQMS-300 O3, -400 CO, -500 SO2, -600 NOx) read directly over TCP port 10000 (`fpi_tcp`); the older `fpi_mysql` (AQMS-Plus) adapter is kept as an alternative
- [x] GC — `synspec_gc` adapter for the Synspec Alpha 115 (CH4 / NMHC measured, THC = CH4 + NMHC calculated; ppb), read-only, commissioned ([docs/commissioning-gc.md](docs/commissioning-gc.md))
- [x] Monitoring — `python -m aqms_logger.status` health check on the station PC; server `aqms-watchdog` sends Telegram / email alerts ([watchdog/README.md](watchdog/README.md))
- [ ] 6 — hourly continuous aggregate + 75% validity + retention (schema.sql ready; enable on server)
- [ ] 7 — service packaging: Windows installer `logger/deploy/windows/install-service.ps1` (NSSM, starts at boot) and systemd unit are ready; on-site acceptance test pending ([logger/deploy/nssm.md](logger/deploy/nssm.md) section 3)

## Quick start (logger)
```bash
cd logger
python -m venv .venv && .venv/Scripts/activate    # Windows;  source .venv/bin/activate on Linux
pip install -r requirements.txt
cp config.example.yaml config.yaml                # edit device IPs, station_id
cp .env.example .env                              # put real MQTT/DB secrets here (NOT in git, NOT in OneDrive)
python -m aqms_logger.main --config config.yaml
```
Run it as a Windows service that starts at boot (one command as administrator; details in
[logger/deploy/nssm.md](logger/deploy/nssm.md)):
```bash
powershell -NoProfile -ExecutionPolicy Bypass -File C:\aqms\logger\deploy\windows\install-service.ps1
```
Only one copy of the logger runs per database: while the service runs, a console copy (such as
the `--once` checks below) refuses to start, so `net stop AQMS-Logger` first.
Is it running and getting data from every instrument? (read only, safe while it runs)
```bash
python -m aqms_logger.status --config config.yaml
```
Minutes missing on the server? The logger keeps 30 days of them: list the gaps on the server,
then check and send them again from the station PC ([logger/deploy/backfill.md](logger/deploy/backfill.md)).

**Commissioning the Fidas** — follow [docs/commissioning-fidas.md](docs/commissioning-fidas.md). Two helpers:
```bash
python -m aqms_logger.probe --host <FIDAS_IP> --port 502 --unit 1   # find the float word order
python -m aqms_logger.main --config config.yaml --once --no-mqtt    # verify decoding, SQLite only
```

**Commissioning the Synspec GC (CH4 / NMHC)** — follow [docs/commissioning-gc.md](docs/commissioning-gc.md).
The probe reads it once, read-only (identity, last run, status, components and units):
```bash
python -m aqms_logger.gc_probe --host <GC_IP> --port 9882 --unit 1
```

## Quick start (ingest, on the server)
```bash
cd ingest
pip install -r requirements.txt
psql "$TSDB_URL" -f schema.sql                    # create hypertable + hourly aggregate
cp config.example.yaml config.yaml && cp .env.example .env
python -m aqms_ingest.main --config config.yaml
```

## Important
- **Secrets** (MQTT password, DB password, TLS keys) live only in `.env` on the target machine —
  never committed, never inside a cloud-synced folder (this repo currently sits under OneDrive;
  move it, or at minimum keep `.env` outside OneDrive). This is a deliberate fix for the old
  system, which hard-coded `sa` credentials everywhere.
- The Fidas float **word/byte order** (`word_order` in config) must be verified once against the
  instrument's on-screen values; default is `ABCD`, common alternative is `CDAB`.
