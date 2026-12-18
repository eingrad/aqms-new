"""Can the PC clock be trusted to stamp a stored minute?

The logger starts at boot, possibly before Windows has set the right time. A PC whose clock
battery is flat comes back from a power cut years in the past; a clock that was ahead gets set
back. Every stored minute is stamped from the PC clock and sent to the server as stamped, so a
minute is stored only if it is
  - not before CLOCK_FLOOR (no real reading is older than this logger), and
  - not before the newest minute already stored (data the clock already stamped).
Otherwise the minute is dropped, with one ERROR in the log when storing stops and one WARNING
when it resumes. The server watchdog then sees the station as silent and alerts.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

log = logging.getLogger(__name__)

# A PC clock before this date is wrong (typically a flat clock battery after a power cut).
CLOCK_FLOOR = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())


def _fmt(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


class MinuteGate:
    """Decides minute by minute whether a finished minute may be stored (epoch seconds, UTC)."""

    def __init__(self, newest_stored: int | None = None, floor: int = CLOCK_FLOOR):
        self.newest = newest_stored
        self.floor = floor
        self.refusing = False

    def accept(self, minute: int) -> bool:
        if minute < self.floor:
            problem = (f"PC clock reads {_fmt(minute)}, before {_fmt(self.floor)}: the clock is "
                       "wrong (flat clock battery?)")
        elif self.newest is not None and minute < self.newest:
            problem = (f"PC clock reads {_fmt(minute)}, behind the newest stored minute "
                       f"({_fmt(self.newest)}): the clock was set back")
        else:
            if self.refusing:
                log.warning("PC clock is plausible again (%s): storing data again", _fmt(minute))
                self.refusing = False
            self.newest = minute if self.newest is None else max(self.newest, minute)
            return True
        if not self.refusing:
            log.error("%s. NOT storing data until the clock is right (Windows time sync)", problem)
            self.refusing = True
        return False
