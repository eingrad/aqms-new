"""MinuteGate: a minute is stored only if the PC clock is plausible."""
import logging
from datetime import datetime, timezone

from aqms_logger.clock import CLOCK_FLOOR, MinuteGate


def _t(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


T = _t(2026, 12, 18, 10, 0)


def test_normal_minutes_pass():
    gate = MinuteGate()
    assert all(gate.accept(T + 60 * i) for i in range(5))
    assert gate.newest == T + 240


def test_empty_database_accepts_any_plausible_minute():
    assert MinuteGate(None).accept(CLOCK_FLOOR)


def test_clock_before_the_floor_is_refused_with_one_error(caplog):
    caplog.set_level(logging.WARNING)
    gate = MinuteGate()
    reset = _t(2019, 1, 1, 0, 0)
    assert not any(gate.accept(reset + 60 * i) for i in range(3))
    assert gate.accept(T)
    assert [r.levelname for r in caplog.records] == ["ERROR", "WARNING"]
    assert "2019-01-01 00:00 UTC, before 2026-01-01" in caplog.records[0].getMessage()


def test_clock_behind_the_newest_stored_minute_is_refused():
    gate = MinuteGate(newest_stored=T)
    assert not gate.accept(T - 600)
    assert gate.accept(T)                                # the same minute may be rewritten
    assert gate.accept(T + 60)
    assert not gate.refusing
