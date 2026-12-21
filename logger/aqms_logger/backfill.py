"""Send the server the minutes it is missing, from the logger's own database.

    .venv\\Scripts\\python -m aqms_logger.backfill GAPS_FILE --config config.yaml
    .venv\\Scripts\\python -m aqms_logger.backfill GAPS_FILE --config config.yaml --send

GAPS_FILE is the output of the server query ingest/tools/missing_minutes.sql saved as a text
file. A line with two UTC times like 2026-12-01T03:12:00Z is one gap (first and last missing
minute), a line with one such time is one missing minute, and other lines are ignored.

Without --send it only reports what the logger has for those minutes. With --send it sends
them again over MQTT, oldest first, as the same messages the logger sends live. The server
stores them with the same upsert, so a minute sent twice is still stored once. The tool uses a
connection of its own (client id <client_id>-backfill, nothing kept on the broker, no
online/offline flag), so the logger service keeps running undisturbed.

Not sent:
  - minutes the logger does not have: it was not running, or they are older than it keeps
    (retention_days);
  - minutes the logger stored without any value (no instrument answered): the server keeps no
    row for those, so they stay in its list;
  - minutes the logger has not sent yet (internet down): the logger service sends those itself.

It only reads the logger's database and changes nothing in it, so it is safe while the service
runs. Exit code: 0 done, 1 not everything was sent, 2 the inputs can't be read.
The whole procedure: deploy/backfill.md.
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .config import LoggerConfig, load_config
from .forwarder import row_to_payload
from .mqtt_publisher import MqttPublisher
from .status import db_path
from .storage import BASE_COLUMNS

MINUTE = timedelta(minutes=1)
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z")
CONNECT_SECONDS = 30      # first connection to the broker
RECONNECT_SECONDS = 120   # connection lost while sending: paho reconnects by itself
ATTEMPTS = 3              # tries per minute before giving up
CHUNK = 500               # rows read from SQLite at a time (short reads; the service keeps writing)
SHOW_GAPS = 100           # gaps listed one by one; all of them count in the totals
PROGRESS_EVERY = 100      # minutes sent between progress lines (and at least every 10 s)

# replaced in tests
_sleep = time.sleep
_now = time.monotonic


class GapFileError(ValueError):
    """A line of the gap list is not a valid gap."""


@dataclass(frozen=True)
class Gap:
    first: datetime   # first missing minute, UTC
    last: datetime    # last missing minute, UTC, inclusive

    @property
    def minutes(self) -> int:
        return (self.last - self.first) // MINUTE + 1


@dataclass
class GapCheck:
    """What the logger's database has for one gap."""
    gap: Gap
    send: list[str] = field(default_factory=list)   # times (as stored) to send again
    no_values: int = 0
    waiting: int = 0
    stored: int = 0

    @property
    def not_in_logger(self) -> int:
        return max(0, self.gap.minutes - self.stored)


# --- the gap list ---------------------------------------------------------------------------
def read_gap_file(path: str) -> str:
    """The text of the gap list: UTF-8 (Notepad) or UTF-16 (PowerShell 5 redirection)."""
    with open(path, "rb") as fh:
        raw = fh.read()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig", errors="replace")


def _parse_time(text: str) -> datetime:
    fmt = "%Y-%m-%dT%H:%M:%SZ" if len(text) == 20 else "%Y-%m-%dT%H:%MZ"
    return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)


def parse_gaps(text: str) -> list[Gap]:
    """The gaps of a gap list, oldest first, overlapping or touching gaps merged."""
    gaps: list[Gap] = []
    for number, line in enumerate(text.splitlines(), 1):
        found = TIME_RE.findall(line)
        if not found:
            continue
        if len(found) > 2:
            raise GapFileError(f"line {number} has more than two times: {line.strip()}")
        try:
            first, last = _parse_time(found[0]), _parse_time(found[-1])
        except ValueError:
            raise GapFileError(f"line {number} has an invalid time: {line.strip()}") from None
        if first.second or last.second:
            raise GapFileError(f"line {number} is not whole minutes: {line.strip()}")
        if last < first:
            raise GapFileError(f"line {number} ends before it starts: {line.strip()}")
        gaps.append(Gap(first, last))

    merged: list[Gap] = []
    for gap in sorted(gaps, key=lambda g: g.first):
        if merged and gap.first <= merged[-1].last + MINUTE:
            if gap.last > merged[-1].last:
                merged[-1] = Gap(merged[-1].first, gap.last)
        else:
            merged.append(gap)
    return merged


# --- the logger's database ------------------------------------------------------------------
def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def param_columns(conn: sqlite3.Connection) -> list[str]:
    names = [row[1] for row in conn.execute("PRAGMA table_info(readings)")]
    if not names:
        raise sqlite3.OperationalError("no readings table")
    return [n for n in names if n not in BASE_COLUMNS]


def check(conn: sqlite3.Connection, station_id: str, gaps: list[Gap]) -> list[GapCheck]:
    """Sort each missing minute: to send again, stored without values, not sent yet, absent."""
    no_value = " AND ".join(f"{_quoted(p)} IS NULL" for p in param_columns(conn)) or "1"
    sql = (f"SELECT time, synced, ({no_value}) FROM readings "
           "WHERE station_id = ? AND time >= ? AND time <= ? ORDER BY time")
    checks = []
    for gap in gaps:
        c = GapCheck(gap)
        for stamp, synced, empty in conn.execute(sql, (station_id, _iso(gap.first), _iso(gap.last))):
            c.stored += 1
            if not synced:
                c.waiting += 1          # the service has not sent it yet; it will
            elif empty:
                c.no_values += 1        # the server stores no row for a minute without values
            else:
                c.send.append(stamp)
        checks.append(c)
    return checks


def logger_span(conn: sqlite3.Connection, station_id: str) -> tuple[str | None, str | None]:
    """The oldest and newest minute in the logger's database."""
    return conn.execute("SELECT MIN(time), MAX(time) FROM readings WHERE station_id = ?",
                        (station_id,)).fetchone()


# --- the report -----------------------------------------------------------------------------
def _local(ts) -> str:
    if isinstance(ts, str):
        ts = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return ts.astimezone().strftime("%Y-%m-%d %H:%M")


def report(checks: list[GapCheck], oldest: str | None, retention_days: int) -> list[str]:
    head = f"{'Missing on the server (local time)':<38}{'minutes':>8}{'to send':>9}" \
           f"{'no values':>11}{'waiting':>9}{'not in logger':>15}"
    lines = [head]
    for c in checks[:SHOW_GAPS]:
        g = c.gap
        when = _local(g.first) if g.minutes == 1 else f"{_local(g.first)} to {_local(g.last)}"
        lines.append(f"{when:<38}{g.minutes:>8}{len(c.send):>9}{c.no_values:>11}{c.waiting:>9}"
                     f"{c.not_in_logger:>15}")
    if len(checks) > SHOW_GAPS:
        lines.append(f"... and {len(checks) - SHOW_GAPS} more gaps (counted in the total)")
    minutes = sum(c.gap.minutes for c in checks)
    to_send = sum(len(c.send) for c in checks)
    no_values = sum(c.no_values for c in checks)
    waiting = sum(c.waiting for c in checks)
    absent = sum(c.not_in_logger for c in checks)
    lines.append(f"{'Total':<38}{minutes:>8}{to_send:>9}{no_values:>11}{waiting:>9}{absent:>15}")
    lines.append("")
    lines.append("  to send        the logger has these minutes: --send sends them to the server again")
    if no_values:
        lines.append("  no values      the logger stored these minutes without any value (no instrument")
        lines.append("                 answered); the server keeps no row for them, so they stay in its list")
    if waiting:
        lines.append("  waiting        the logger has not sent these yet (internet down?); its service sends")
        lines.append("                 them by itself")
    if absent:
        since = f"its oldest minute is {_local(oldest)}" if oldest else "its database is empty"
        lines.append("  not in logger  the logger was not running then, or they are older than it keeps")
        lines.append(f"                 ({since}; retention_days: {retention_days})")
    return lines


# --- sending --------------------------------------------------------------------------------
def _wait_connected(publisher, seconds: float) -> bool:
    deadline = _now() + seconds
    while not publisher.connected:
        if _now() >= deadline:
            return False
        _sleep(0.2)
    return True


def _publish(publisher, topic: str, payload: dict) -> str | None:
    """Publish one minute; None once the broker acknowledged it, else why not."""
    for _ in range(ATTEMPTS):
        if not _wait_connected(publisher, RECONNECT_SECONDS):
            return f"the connection to the broker was lost for over {RECONNECT_SECONDS} s"
        if publisher.publish_json(topic, payload):
            return None
        _sleep(1)
    return f"the broker did not acknowledge minute {payload['ts']} ({ATTEMPTS} tries)"


def send(conn: sqlite3.Connection, station_id: str, checks: list[GapCheck], publisher,
         topic: str, rate: float, out=print) -> tuple[int, int, str | None]:
    """Send the minutes of `checks` oldest first, at most `rate` a second.

    Returns (sent, gone, why it stopped or None); gone counts minutes no longer in the
    database (pruned since the check)."""
    total = sum(len(c.send) for c in checks)
    sent = gone = 0
    started = shown = next_at = _now()
    try:
        for c in checks:
            for i in range(0, len(c.send), CHUNK):
                chunk = c.send[i:i + CHUNK]
                cur = conn.cursor()
                cur.row_factory = sqlite3.Row
                cur.execute("SELECT * FROM readings WHERE station_id = ? AND time >= ? "
                            "AND time <= ?", (station_id, chunk[0], chunk[-1]))
                rows = {r["time"]: dict(r) for r in cur}
                for stamp in chunk:
                    row = rows.get(stamp)
                    payload = row_to_payload(row) if row else None
                    if not payload or not payload["values"]:
                        gone += 1
                        continue
                    wait = next_at - _now()
                    if wait > 0:
                        _sleep(wait)
                    next_at = max(next_at, _now()) + 1.0 / rate
                    why = _publish(publisher, topic, payload)
                    if why:
                        return sent, gone, why
                    sent += 1
                    if sent % PROGRESS_EVERY == 0 or _now() - shown >= 10:
                        shown = _now()
                        speed = sent / max(shown - started, 1e-6)
                        out(f"  {sent} of {total} sent, now at {_local(stamp)} "
                            f"({speed:.0f} a second)")
    except KeyboardInterrupt:
        return sent, gone, "stopped with Ctrl+C"
    return sent, gone, None


def _positive(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be more than 0")
    return value


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Check, and with --send send again, the minutes the server is missing "
                    "(from the logger's own database; see deploy/backfill.md)")
    ap.add_argument("gaps", help="text file with the output of the server query "
                                 "ingest/tools/missing_minutes.sql")
    ap.add_argument("--config", default="config.yaml", help="the logger's config.yaml")
    ap.add_argument("--db", help="SQLite file (default: sqlite_path of the config, next to it)")
    ap.add_argument("--send", action="store_true",
                    help="send the minutes the logger has (without it, only report)")
    ap.add_argument("--rate", type=_positive, default=20.0,
                    help="send at most this many minutes a second (default 20)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    try:
        cfg = load_config(args.config)
    except Exception as exc:                         # missing file, bad YAML, missing .env var
        print(f"Cannot read {args.config}: {exc}")
        return 2
    try:
        text = read_gap_file(args.gaps)
        gaps = parse_gaps(text)
    except OSError as exc:
        print(f"Cannot read {args.gaps}: {exc}")
        return 2
    except GapFileError as exc:
        print(f"Cannot use {args.gaps}: {exc}")
        return 2
    if not gaps:
        if "first_missing_utc" in text:
            print("The server is missing no minutes: nothing to do.")
            return 0
        print(f"No missing minutes in {args.gaps} (no times like 2026-12-01T03:12:00Z). Save the "
              "whole output of the server query missing_minutes.sql in it.")
        return 2
    db = args.db or db_path(args.config, cfg)
    if not os.path.exists(db):
        print(f"No logger database at {db} - has the logger run with this config?")
        return 2

    conn = sqlite3.connect(db, timeout=5)
    try:
        conn.execute("PRAGMA query_only = ON")
        checks = check(conn, cfg.station_id, gaps)
        oldest, newest = logger_span(conn, cfg.station_id)
        print(f"AQMS backfill - station {cfg.station_id} - {datetime.now():%Y-%m-%d %H:%M:%S}")
        span = f"minutes from {_local(oldest)} to {_local(newest)}" if oldest else "empty"
        print(f"Logger database: {db} ({span})")
        print(f"Gap list: {args.gaps} ({len(gaps)} gaps, "
              f"{sum(g.minutes for g in gaps)} minutes missing on the server)")
        print()
        print("\n".join(report(checks, oldest, cfg.retention_days)))
        print()
        total = sum(len(c.send) for c in checks)
        if not total:
            print("Nothing to send.")
            return 0
        if not args.send:
            print(f"To send these {total} minutes, run the same command again with --send at the end.")
            return 0
        return _send(conn, cfg, checks, total, args.rate)
    except sqlite3.Error as exc:
        print(f"Cannot read {db}: {exc}")
        return 2
    finally:
        conn.close()


def _send(conn, cfg: LoggerConfig, checks: list[GapCheck], total: int, rate: float) -> int:
    seconds = total / rate
    took = f"about {seconds / 60:.0f} min" if seconds >= 90 else f"about {max(seconds, 1):.0f} s"
    print(f"Sending {total} minutes to {cfg.topic}, at most {rate:g} a second ({took}).")
    print("While it runs, the dashboard's live values can show these old minutes; they are the")
    print("current ones again within a minute after it ends. Ctrl+C stops it; sending again is safe.")
    mqtt_cfg = dataclasses.replace(cfg.mqtt, client_id=f"{cfg.mqtt.client_id}-backfill")
    publisher = MqttPublisher(mqtt_cfg, status_topic=None, station_id=cfg.station_id,
                              clean_session=True)
    print(f"Connecting to {mqtt_cfg.host}:{mqtt_cfg.port} as {mqtt_cfg.client_id} ...")
    sent = gone = 0
    why = None
    oldest_sent = next(c.send[0] for c in checks if c.send)
    try:
        publisher.connect()
        if not _wait_connected(publisher, CONNECT_SECONDS):
            why = (f"no connection to the broker within {CONNECT_SECONDS} s (internet down, or "
                   "see the messages above)")
        else:
            sent, gone, why = send(conn, cfg.station_id, checks, publisher, cfg.topic, rate)
    except KeyboardInterrupt:
        why = "stopped with Ctrl+C"
    finally:
        publisher.close()

    print()
    if gone:
        print(f"{gone} minutes were no longer in the logger's database (it deletes minutes older "
              f"than retention_days: {cfg.retention_days}).")
    if why:
        print(f"NOT DONE: {sent} of {total} minutes sent; {why}.")
        print("Sending again is safe: run missing_minutes.sql on the server again for a new gap "
              "list, then this again.")
        return 1
    days = (datetime.now(timezone.utc)
            - datetime.strptime(oldest_sent, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days + 1
    print(f"DONE: {sent} minutes sent. Now on the server:")
    print("  1. run missing_minutes.sql again: the minutes sent should no longer be listed")
    print(f"  2. run refresh_hourly.sql with -v days={days}, so the hourly averages include them")
    return 0


if __name__ == "__main__":
    sys.exit(main())
