"""Backfill tool (python -m aqms_logger.backfill): gap list, what the logger has, sending again."""
import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from aqms_logger import backfill, mqtt_publisher
from aqms_logger.backfill import Gap, GapFileError, parse_gaps
from aqms_logger.config import MqttConfig
from aqms_logger.forwarder import row_to_payload
from aqms_logger.models import Reading
from aqms_logger.storage import Storage

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 3, 0, tzinfo=UTC)


def _m(n: int) -> datetime:
    return T0 + timedelta(minutes=n)


def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


# The output of ingest/tools/missing_minutes.sql as psql prints it (aligned).
PSQL_OUTPUT = """\
  station   |     from_myt     |      to_myt      | minutes_checked | minutes_stored | minutes_missing
------------+------------------+------------------+-----------------+----------------+-----------------
 TNBJ-AQMS1 | 2026-11-21 19:30 | 2026-12-21 19:28 |           43199 |          43166 |              33
(1 row)

  first_missing_utc   |   last_missing_utc   | minutes |     from_myt     |      to_myt
----------------------+----------------------+---------+------------------+------------------
 2026-12-01T03:10:00Z | 2026-12-01T03:39:00Z |      30 | 2026-12-01 11:10 | 2026-12-01 11:39
 2026-12-02T16:00:00Z | 2026-12-02T16:00:00Z |       1 | 2026-12-03 00:00 | 2026-12-03 00:00
 2026-12-05T00:00:00Z | 2026-12-05T00:01:00Z |       2 | 2026-12-05 08:00 | 2026-12-05 08:01
(3 rows)
"""


# --- the gap list -----------------------------------------------------------------------------
def test_parse_psql_output():
    assert parse_gaps(PSQL_OUTPUT) == [
        Gap(_m(10), _m(39)),
        Gap(datetime(2026, 12, 2, 16, 0, tzinfo=UTC), datetime(2026, 12, 2, 16, 0, tzinfo=UTC)),
        Gap(datetime(2026, 12, 5, 0, 0, tzinfo=UTC), datetime(2026, 12, 5, 0, 1, tzinfo=UTC)),
    ]
    assert [g.minutes for g in parse_gaps(PSQL_OUTPUT)] == [30, 1, 2]


def test_parse_hand_written_lines():
    text = "one minute 2026-12-01T03:05Z\n2026-12-01T03:20Z  2026-12-01T03:22Z\nnote, no time\n"
    assert parse_gaps(text) == [Gap(_m(5), _m(5)), Gap(_m(20), _m(22))]


def test_parse_merges_overlaps_and_sorts():
    text = ("2026-12-01T03:20:00Z 2026-12-01T03:30:00Z\n"
            "2026-12-01T03:00:00Z 2026-12-01T03:05:00Z\n"
            "2026-12-01T03:25:00Z 2026-12-01T03:40:00Z\n"   # overlaps the first
            "2026-12-01T03:06:00Z 2026-12-01T03:06:00Z\n"   # touches 03:00-03:05
            "2026-12-01T03:21:00Z 2026-12-01T03:22:00Z\n")  # inside
    assert parse_gaps(text) == [Gap(_m(0), _m(6)), Gap(_m(20), _m(40))]


def test_parse_the_same_list_twice_is_the_same_list():
    assert parse_gaps(PSQL_OUTPUT + PSQL_OUTPUT) == parse_gaps(PSQL_OUTPUT)


@pytest.mark.parametrize("line, why", [
    ("2026-12-01T03:00:00Z 2026-12-01T03:05:00Z 2026-12-01T03:07:00Z", "more than two"),
    ("2026-12-01T03:00:30Z 2026-12-01T03:05:00Z", "whole minutes"),
    ("2026-12-01T03:05:00Z 2026-12-01T03:00:00Z", "ends before"),
    ("2026-13-01T03:00:00Z", "invalid time"),
])
def test_parse_refuses_a_bad_line(line, why):
    with pytest.raises(GapFileError, match=why) as err:
        parse_gaps("header\n" + line + "\n")
    assert "line 2" in str(err.value)


@pytest.mark.parametrize("encoding, bom", [("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"),
                                           ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")])
def test_read_gap_file_from_notepad_or_powershell(tmp_path, encoding, bom):
    path = tmp_path / "gaps.txt"
    path.write_bytes(bom + PSQL_OUTPUT.replace("\n", "\r\n").encode(encoding))
    assert parse_gaps(backfill.read_gap_file(str(path))) == parse_gaps(PSQL_OUTPUT)


# --- what the logger has ----------------------------------------------------------------------
PARAMS = ["PM2_5", "PM10", "SO2"]


def _logger_db(tmp_path, minutes: dict, station="TEST") -> str:
    """minutes: {n: (synced, {param: value})} -> path of a logger database."""
    path = str(tmp_path / "logger.db")
    st = Storage(path)
    st.ensure_param_columns(PARAMS)
    for n, (synced, values) in minutes.items():
        values = values or {p: None for p in PARAMS}
        st.insert_readings([Reading(_m(n), station, "d", p, v, "") for p, v in values.items()])
        if synced:
            st.mark_synced(_iso(_m(n)), station)
    st.close()
    return path


GOOD = {"PM2_5": 12.5, "PM10": 30.0, "SO2": 1.25}
#  0..9    on the server
#  10..19  missing; the logger has them (sent once already)                 -> to send
#  20      missing; stored with no value (no instrument answered)           -> no values
#  21      missing; one value is enough                                     -> to send
#  22..23  missing; not sent yet (internet down)                            -> waiting
#  24..29  missing; the logger was not running                              -> not in logger
LOGGER = {**{n: (True, GOOD) for n in range(0, 20)}, 20: (True, None),
          21: (True, {"PM2_5": None, "PM10": None, "SO2": 0.5}),
          22: (False, GOOD), 23: (False, None)}


def _checks(tmp_path, gaps, minutes=LOGGER):
    conn = sqlite3.connect(_logger_db(tmp_path, minutes))
    try:
        return backfill.check(conn, "TEST", gaps)
    finally:
        conn.close()


def test_check_sorts_every_missing_minute(tmp_path):
    [c] = _checks(tmp_path, [Gap(_m(10), _m(29))])
    assert c.send == [_iso(_m(n)) for n in [*range(10, 20), 21]]
    assert (c.no_values, c.waiting, c.not_in_logger) == (1, 2, 6)
    assert len(c.send) + c.no_values + c.waiting + c.not_in_logger == c.gap.minutes == 20


def test_check_reads_only_this_station(tmp_path):
    path = _logger_db(tmp_path, LOGGER)
    st = Storage(path)
    st.insert_readings([Reading(_m(25), "OTHER", "d", "PM2_5", 1.0, "")])
    st.mark_synced(_iso(_m(25)), "OTHER")
    st.close()
    conn = sqlite3.connect(path)
    [c] = backfill.check(conn, "TEST", [Gap(_m(24), _m(29))])
    conn.close()
    assert (c.send, c.not_in_logger) == ([], 6)


def test_report_totals_and_explains_only_what_occurs(tmp_path):
    checks = _checks(tmp_path, [Gap(_m(10), _m(19)), Gap(_m(20), _m(29))])
    text = "\n".join(backfill.report(checks, _iso(_m(0)), 30))
    total = [line for line in text.splitlines() if line.startswith("Total")][0]
    assert total.split() == ["Total", "20", "11", "1", "2", "6"]
    assert "no values" in text.split("Total")[1] and "waiting " in text.split("Total")[1]
    assert "retention_days: 30" in text

    only_to_send = "\n".join(backfill.report(checks[:1], _iso(_m(0)), 30)).split("Total")[1]
    assert "to send" in only_to_send
    assert "no values " not in only_to_send and "not in logger " not in only_to_send


# --- sending ----------------------------------------------------------------------------------
class _Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(backfill, "_now", c.now)
    monkeypatch.setattr(backfill, "_sleep", c.sleep)
    return c


class _Publisher:
    """A broker connection: `drops` = {publish number: seconds offline after it}."""

    def __init__(self, clock, nack=(), drops=None):
        self.clock = clock
        self.nack = set(nack)          # publish numbers that get no PUBACK
        self.drops = drops or {}
        self.offline_until = 0.0
        self.calls = 0
        self.sent = []

    @property
    def connected(self):
        return self.clock.t >= self.offline_until

    def publish_json(self, topic, payload, timeout=5.0):
        if not self.connected:
            return False
        self.calls += 1
        if self.calls in self.drops:
            self.offline_until = self.clock.t + self.drops[self.calls]
            return False
        if self.calls in self.nack:
            return False
        self.sent.append((topic, payload, self.clock.t))
        return True


def _send(tmp_path, publisher, gaps, rate=1000.0):
    """(sent, gone, why) of sending `gaps` from a logger database holding LOGGER."""
    conn = sqlite3.connect(_logger_db(tmp_path, LOGGER))
    try:
        checks = backfill.check(conn, "TEST", gaps)
        return backfill.send(conn, "TEST", checks, publisher, "aqms/TEST/readings", rate,
                             out=lambda line: None)
    finally:
        conn.close()


def test_send_publishes_the_live_message_oldest_first(tmp_path, clock):
    pub = _Publisher(clock)
    assert _send(tmp_path, pub, [Gap(_m(10), _m(19)), Gap(_m(20), _m(29))]) == (11, 0, None)
    assert [p["ts"] for _, p, _ in pub.sent] == [_iso(_m(n)) for n in [*range(10, 20), 21]]
    conn = sqlite3.connect(str(tmp_path / "logger.db"))
    conn.row_factory = sqlite3.Row
    first = dict(conn.execute("SELECT * FROM readings WHERE time = ?", (_iso(_m(10)),)).fetchone())
    conn.close()
    assert pub.sent[0][1] == row_to_payload(first) == {     # what the logger sends live
        "station_id": "TEST", "ts": _iso(_m(10)), "values": GOOD}
    assert pub.sent[-1][1]["values"] == {"SO2": 0.5}          # only the values it has
    assert {t for t, _, _ in pub.sent} == {"aqms/TEST/readings"}


def test_send_keeps_to_the_rate(tmp_path, clock):
    pub = _Publisher(clock)
    _send(tmp_path, pub, [Gap(_m(10), _m(19))], rate=4)
    times = [t for _, _, t in pub.sent]
    assert len(times) == 10
    assert all(b - a >= 0.25 - 1e-9 for a, b in zip(times, times[1:]))


def test_send_waits_for_the_connection_to_come_back(tmp_path, clock):
    pub = _Publisher(clock, drops={3: 50.0}, nack={6})
    assert _send(tmp_path, pub, [Gap(_m(10), _m(19))]) == (10, 0, None)
    assert [p["ts"] for _, p, _ in pub.sent] == [_iso(_m(n)) for n in range(10, 20)]


def test_send_stops_when_the_connection_stays_lost(tmp_path, clock):
    pub = _Publisher(clock, drops={3: 10_000.0})
    sent, gone, why = _send(tmp_path, pub, [Gap(_m(10), _m(19))])
    assert sent == 2 and "connection to the broker was lost" in why


def test_send_stops_when_a_minute_is_never_acknowledged(tmp_path, clock):
    pub = _Publisher(clock, nack={2, 3, 4})
    sent, gone, why = _send(tmp_path, pub, [Gap(_m(10), _m(19))])
    assert sent == 1 and "did not acknowledge minute " + _iso(_m(11)) in why


def test_send_skips_minutes_deleted_since_the_check(tmp_path, clock):
    path = _logger_db(tmp_path, LOGGER)
    conn = sqlite3.connect(path)
    checks = backfill.check(conn, "TEST", [Gap(_m(10), _m(19))])
    conn.execute("DELETE FROM readings WHERE time <= ?", (_iso(_m(12)),))   # pruned meanwhile
    conn.commit()
    pub = _Publisher(clock)
    assert backfill.send(conn, "TEST", checks, pub, "t", 1000.0, out=lambda line: None) == (7, 3, None)
    conn.close()


# --- the command ------------------------------------------------------------------------------
CONFIG = "station_id: TEST\nsqlite_path: logger.db\nretention_days: 30\n" \
         "mqtt: {host: broker.example, port: 443, client_id: aqms-logger-test}\ndevices: []\n"


def _files(tmp_path, gaps_text, minutes=LOGGER):
    _logger_db(tmp_path, minutes)
    (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
    (tmp_path / "gaps.txt").write_text(gaps_text, encoding="utf-8")
    return str(tmp_path / "gaps.txt"), str(tmp_path / "config.yaml")


def _digest(path) -> str:
    conn = sqlite3.connect(path)
    dump = "\n".join(conn.iterdump())
    conn.close()
    return hashlib.sha256(dump.encode()).hexdigest()


GAPS = "2026-12-01T03:10:00Z | 2026-12-01T03:29:00Z | 20\n"


class _FakeMqtt:
    made = []

    def __init__(self, cfg, status_topic=None, station_id="", clean_session=False):
        self.cfg, self.status_topic, self.clean_session = cfg, status_topic, clean_session
        self.connected = False
        self.sent = []
        self.closed = False
        _FakeMqtt.made.append(self)

    def connect(self):
        self.connected = True

    def publish_json(self, topic, payload, timeout=5.0):
        self.sent.append((topic, payload))
        return True

    def close(self):
        self.closed = True


@pytest.fixture
def fake_mqtt(monkeypatch, clock):
    _FakeMqtt.made = []
    monkeypatch.setattr(backfill, "MqttPublisher", _FakeMqtt)
    return _FakeMqtt


def test_check_only_reports_and_changes_nothing(tmp_path, capsys, fake_mqtt):
    gaps, config = _files(tmp_path, GAPS)
    before = _digest(tmp_path / "logger.db")
    assert backfill.main([gaps, "--config", config]) == 0
    out = capsys.readouterr().out
    assert "1 gaps, 20 minutes missing on the server" in out
    assert "To send these 11 minutes, run the same command again with --send" in out
    assert fake_mqtt.made == []                                   # no connection at all
    assert _digest(tmp_path / "logger.db") == before


def test_send_uses_a_connection_of_its_own(tmp_path, capsys, fake_mqtt):
    gaps, config = _files(tmp_path, GAPS)
    before = _digest(tmp_path / "logger.db")
    assert backfill.main([gaps, "--config", config, "--send"]) == 0
    [pub] = fake_mqtt.made
    assert pub.cfg.client_id == "aqms-logger-test-backfill"      # does not kick the service off
    assert pub.cfg.host == "broker.example" and pub.cfg.port == 443
    assert pub.status_topic is None and pub.clean_session is True
    assert [p["ts"] for _, p in pub.sent] == [_iso(_m(n)) for n in [*range(10, 20), 21]]
    assert {t for t, _ in pub.sent} == {"aqms/TEST/readings"}
    assert pub.closed
    out = capsys.readouterr().out
    assert "DONE: 11 minutes sent" in out and "refresh_hourly.sql with -v days=" in out
    assert _digest(tmp_path / "logger.db") == before               # synced flags untouched


def test_send_reports_when_the_broker_cannot_be_reached(tmp_path, capsys, fake_mqtt, monkeypatch):
    monkeypatch.setattr(_FakeMqtt, "connect", lambda self: None)  # never connects
    gaps, config = _files(tmp_path, GAPS)
    assert backfill.main([gaps, "--config", config, "--send"]) == 1
    out = capsys.readouterr().out
    assert "NOT DONE: 0 of 11 minutes sent" in out and "no connection to the broker" in out
    assert fake_mqtt.made[0].closed


def test_ctrl_c_stops_cleanly(tmp_path, capsys, fake_mqtt, monkeypatch):
    def interrupted(self, topic, payload, timeout=5.0):
        if len(self.sent) == 3:
            raise KeyboardInterrupt
        self.sent.append((topic, payload))
        return True
    monkeypatch.setattr(_FakeMqtt, "publish_json", interrupted)
    gaps, config = _files(tmp_path, GAPS)
    assert backfill.main([gaps, "--config", config, "--send"]) == 1
    assert "NOT DONE: 3 of 11 minutes sent; stopped with Ctrl+C" in capsys.readouterr().out
    assert fake_mqtt.made[0].closed


def test_ctrl_c_while_connecting(tmp_path, capsys, fake_mqtt, monkeypatch):
    def interrupted(self):
        raise KeyboardInterrupt
    monkeypatch.setattr(_FakeMqtt, "connect", interrupted)
    gaps, config = _files(tmp_path, GAPS)
    assert backfill.main([gaps, "--config", config, "--send"]) == 1
    assert "NOT DONE: 0 of 11 minutes sent; stopped with Ctrl+C" in capsys.readouterr().out
    assert fake_mqtt.made[0].closed


def test_nothing_to_send(tmp_path, capsys, fake_mqtt):
    gaps, config = _files(tmp_path, "2026-12-01T03:24:00Z 2026-12-01T03:29:00Z\n")
    assert backfill.main([gaps, "--config", config, "--send"]) == 0
    assert "Nothing to send." in capsys.readouterr().out
    assert fake_mqtt.made == []


def test_server_missing_nothing(tmp_path, capsys, fake_mqtt):
    empty = (" first_missing_utc | last_missing_utc | minutes | from_myt | to_myt\n"
             "-------------------+------------------+---------+----------+--------\n(0 rows)\n")
    gaps, config = _files(tmp_path, empty)
    assert backfill.main([gaps, "--config", config]) == 0
    assert "missing no minutes" in capsys.readouterr().out


@pytest.mark.parametrize("gaps_text, expect", [
    ("hello\n", "No missing minutes in"),
    ("2026-12-01T03:10:30Z\n", "not whole minutes"),
])
def test_unusable_gap_list(tmp_path, capsys, fake_mqtt, gaps_text, expect):
    gaps, config = _files(tmp_path, gaps_text)
    assert backfill.main([gaps, "--config", config]) == 2
    assert expect in capsys.readouterr().out


def test_missing_inputs(tmp_path, capsys, fake_mqtt):
    gaps, config = _files(tmp_path, GAPS)
    assert backfill.main([str(tmp_path / "nope.txt"), "--config", config]) == 2
    assert backfill.main([gaps, "--config", config, "--db", str(tmp_path / "none.db")]) == 2
    assert not (tmp_path / "none.db").exists()                      # not created
    assert backfill.main([gaps, "--config", str(tmp_path / "none.yaml")]) == 2


def test_rate_must_be_positive(tmp_path, fake_mqtt):
    gaps, config = _files(tmp_path, GAPS)
    with pytest.raises(SystemExit):
        backfill.main([gaps, "--config", config, "--rate", "0"])


# --- the publisher option ---------------------------------------------------------------------
def test_publisher_session_is_kept_unless_asked(monkeypatch):
    made = []

    class _Client:
        def __init__(self, *args, **kwargs):
            made.append(kwargs)

        def __getattr__(self, name):
            return lambda *a, **kw: None

    monkeypatch.setattr(mqtt_publisher.mqtt, "Client", _Client)
    mqtt_publisher.MqttPublisher(MqttConfig(host="x"))
    mqtt_publisher.MqttPublisher(MqttConfig(host="x"), clean_session=True)
    assert [m["clean_session"] for m in made] == [False, True]
