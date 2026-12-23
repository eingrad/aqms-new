"""The continuous loop when the PC clock steps (Windows setting the time after boot, a flat
clock battery) or an instrument is slow. The real run() with a fake clock and a fake
instrument; nothing touches the network."""
import logging
import sqlite3
from datetime import datetime, timezone

import pytest

from aqms_logger import main
from aqms_logger.instance_lock import AlreadyRunning, InstanceLock
from aqms_logger.models import Reading

START = datetime(2026, 12, 18, 10, 0, 7, tzinfo=timezone.utc).timestamp()
DAY = 86400


class FakeClock:
    """time.time() can be stepped like the PC clock; time.monotonic() only moves forward."""

    def __init__(self, wall: float):
        self.wall = wall
        self.mono = 1000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def perf_counter(self):                       # read times are measured on this one
        return self.mono

    def sleep(self, seconds):
        self.wall += seconds
        self.mono += seconds


class FakeInstrument:
    """Parameter X = the poll number. A poll takes 0.2 s; `events` {poll: {"slow": s} or
    {"step": s}} makes that poll slow, or steps the PC clock right after it."""
    name = "dev"

    def __init__(self, clock: FakeClock, polls: int, events: dict):
        self.clock, self.polls, self.events = clock, polls, events
        self.n = 0
        self.times: list[float] = []             # monotonic time of each poll

    def read(self, ts):
        self.n += 1
        self.times.append(self.clock.mono)
        event = self.events.get(self.n, {})
        self.clock.sleep(0.2 + event.get("slow", 0))
        self.clock.wall += event.get("step", 0)
        if self.n >= self.polls:
            main._running = False
        return [Reading(ts, "TEST", "dev", "X", float(self.n), "u")]

    def close(self):
        pass

    def gaps(self, after_poll: int = 0) -> list[float]:
        t = self.times[after_poll:]
        return [round(b - a, 3) for a, b in zip(t, t[1:])]


@pytest.fixture
def run_logger(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        "station_id: TEST\nsqlite_path: logger.db\nsample_interval_seconds: 5\nmqtt: {host: x}\n"
        "devices:\n  - {name: dev, type: modbus_tcp, registers: [{parameter: X, address: 0}]}\n",
        encoding="utf-8")
    monkeypatch.setattr(main, "_running", True)

    def run(polls: int, events: dict | None = None, start: float = START):
        main._running = True                             # the instrument stops each run
        clock = FakeClock(start)
        instrument = FakeInstrument(clock, polls, events or {})
        monkeypatch.setattr(main, "time", clock)
        monkeypatch.setattr(main, "build_adapter", lambda device, station_id: instrument)
        main.run(str(tmp_path / "config.yaml"), no_mqtt=True)
        conn = sqlite3.connect(tmp_path / "logger.db")
        rows = dict(conn.execute('SELECT time, "X" FROM readings ORDER BY time'))
        conn.close()
        return instrument, rows

    return run


def test_steady_pace_and_one_row_per_minute(run_logger):
    instrument, rows = run_logger(polls=60)
    assert set(instrument.gaps()) == {5.0}
    assert list(rows)[:4] == ["2026-12-18T10:00:00Z", "2026-12-18T10:01:00Z",
                              "2026-12-18T10:02:00Z", "2026-12-18T10:03:00Z"]
    assert rows["2026-12-18T10:00:00Z"] == 6.0           # polls 1..11 (10:00:07 .. 10:00:57)
    assert rows["2026-12-18T10:01:00Z"] == 17.5          # polls 12..23


def test_clock_set_forward_does_not_burst_the_polling(run_logger):
    # before: the logger caught up the whole day at full speed (0.2 s between polls)
    instrument, rows = run_logger(polls=90, events={30: {"step": DAY}})
    assert set(instrument.gaps()) == {5.0}                # no burst, no pause
    assert "2026-12-18T10:02:00Z" in rows                # the minute in progress at the step
    assert "2026-12-19T10:03:00Z" in rows                # then on the corrected clock


def test_clock_set_back_keeps_polling_and_keeps_stored_minutes(run_logger, caplog):
    # before: no polling at all until the clock was back where it had been (10 min)
    caplog.set_level(logging.WARNING)
    instrument, rows = run_logger(polls=200, events={30: {"step": -600}})
    assert set(instrument.gaps()) == {5.0}                # no burst, no pause
    # minutes stored before the step keep their values (polls <= 30); nothing is stamped
    # with the repeated 09:52..10:01 clock
    assert rows["2026-12-18T10:00:00Z"] == 6.0 and rows["2026-12-18T10:01:00Z"] == 17.5
    assert not [t for t in rows if "T09:5" in t]
    assert "2026-12-18T10:05:00Z" in rows
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "the clock was set back" in errors[0]
    assert any("plausible again" in r.getMessage() for r in caplog.records)


def test_flat_clock_battery_stores_nothing_until_the_time_is_set(run_logger, caplog):
    caplog.set_level(logging.WARNING)
    wrong = datetime(2019, 1, 1, 0, 0, 7, tzinfo=timezone.utc).timestamp()
    instrument, rows = run_logger(polls=90, start=wrong, events={30: {"step": START - wrong}})
    assert set(instrument.gaps()) == {5.0}                # no burst, no pause
    assert rows and all(t >= "2026-12-18" for t in rows)
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "2019-01-01" in errors[0] and "flat clock battery" in errors[0]


def test_slow_instrument_is_not_followed_by_a_burst(run_logger):
    # poll 10 takes 30 s (an analyzer timing out); before, the next 5 polls came back to back
    instrument, _ = run_logger(polls=30, events={10: {"slow": 30}})
    gaps = instrument.gaps()
    assert gaps[9] == 30.2                               # the slow poll itself
    assert min(gaps[10:]) == 5.0


def test_restart_continues_after_the_stored_minutes(run_logger):
    run_logger(polls=40)
    _, rows = run_logger(polls=40, start=START + 600)    # restarted 10 min later
    assert "2026-12-18T10:02:00Z" in rows and "2026-12-18T10:12:00Z" in rows


def test_second_copy_is_refused(tmp_path, run_logger, monkeypatch):
    monkeypatch.setattr(main, "LOCK_WAIT_SECONDS", 0)
    holder = InstanceLock(str(tmp_path / "logger.db"))
    holder.acquire(wait_seconds=0)
    try:
        with pytest.raises(AlreadyRunning, match="already running"):
            run_logger(polls=5)
        monkeypatch.setattr("sys.argv", ["aqms_logger.main", "--config", "config.yaml"])
        monkeypatch.setattr(main.signal, "signal", lambda *a: None)
        with pytest.raises(SystemExit) as exc:
            main.main()
        assert exc.value.code == main.EXIT_ALREADY_RUNNING
    finally:
        holder.release()
    assert not (tmp_path / "logger.db").exists()         # the second copy never opened it


def _read_time_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("read times")]


def test_read_times_are_logged_ten_minutes_after_the_start_and_at_the_stop(run_logger, caplog):
    caplog.set_level(logging.INFO)
    run_logger(polls=140)                     # 10:00:07 .. 10:11:42; each poll takes 0.2 s
    lines = _read_time_lines(caplog)
    assert lines == [
        # at 10:10:02, the minute end about 10 minutes after the start: polls 1..119
        "read times, last 10 min: a round of all instruments took avg 200 ms, slowest 200 ms; "
        "longer than the 5 s sample interval: 0 of 119 rounds",
        "read times: dev avg 200 ms, slowest 200 ms (119 reads)",
        # at the stop: polls 120..140
        "read times, last 2 min: a round of all instruments took avg 200 ms, slowest 200 ms; "
        "longer than the 5 s sample interval: 0 of 21 rounds",
        "read times: dev avg 200 ms, slowest 200 ms (21 reads)",
    ]


def test_a_slow_answer_shows_in_the_read_times(run_logger, caplog):
    caplog.set_level(logging.INFO)
    run_logger(polls=20, events={5: {"slow": 6}})    # poll 5 takes 6.2 s, longer than 5 s
    lines = _read_time_lines(caplog)                 # under 10 minutes: only at the stop
    assert lines == [
        "read times, last 2 min: a round of all instruments took avg 500 ms, slowest 6200 ms; "
        "longer than the 5 s sample interval: 1 of 20 rounds",
        "read times: dev avg 500 ms, slowest 6200 ms (20 reads)",
    ]


def test_read_times_then_every_hour(run_logger, caplog):
    caplog.set_level(logging.INFO)
    run_logger(polls=900)                     # 10:00:07 .. 11:15:02
    lines = _read_time_lines(caplog)
    assert len(lines) == 6                    # 10:10:02, 11:10:02 and the stop; 2 lines each
    assert lines[2] == ("read times, last 60 min: a round of all instruments took avg 200 ms, "
                        "slowest 200 ms; longer than the 5 s sample interval: 0 of 720 rounds")
    assert lines[3] == "read times: dev avg 200 ms, slowest 200 ms (720 reads)"
