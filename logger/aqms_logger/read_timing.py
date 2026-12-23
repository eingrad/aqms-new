"""How long the instruments take to answer, summed up in the log.

The logger times every read of every instrument (one `adapter.read()` per sample) and every
round (all instruments, one sample). About ten minutes after the start, then once an hour (at a
minute end) and when it stops, it logs lines like these:

    read times, last 60 min: a round of all instruments took avg 420 ms, slowest 1850 ms; longer than the 5 s sample interval: 0 of 720 rounds
    read times: fidas avg 38 ms, slowest 210 ms (720 reads)
    read times: fpi_o3 avg 85 ms, slowest 310 ms (718 reads); without data: 2 reads, slowest 1503 ms

A round has to fit well inside `sample_interval_seconds`. When one takes longer, the next
sample starts at once, so that minute has fewer samples.

Per instrument, avg and slowest count only reads that returned data (a real answer). A read
without data is an instrument that did not answer in time, or one that is left alone for a
while after a failure; those are counted apart, with the longest wait.
"""
from __future__ import annotations

FIRST_SUMMARY_SECONDS = 600.0    # the first summary, so a restart can be checked soon
SUMMARY_SECONDS = 3600.0         # then once an hour
# Summaries are checked at minute ends, a few seconds after the minute (the sampling phase).
# Due a little early, so a phase that moved by a few seconds cannot push one to the next minute.
DUE_EARLY_SECONDS = 30.0


class _Times:
    """Count, average and maximum of a series of durations in seconds."""

    def __init__(self) -> None:
        self.count = 0
        self.total = 0.0
        self.slowest = 0.0

    def add(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        self.slowest = max(self.slowest, seconds)

    @property
    def average(self) -> float:
        return self.total / self.count if self.count else 0.0


def _ms(seconds: float) -> str:
    return f"{seconds * 1000:.0f} ms"


def _s(seconds: float) -> str:
    return f"{seconds:g} s"


def _count(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


class ReadTimer:
    """Collects read times; `summary()` gives the log lines and starts a new period."""

    def __init__(self, interval_seconds: float, now: float,
                 first_seconds: float = FIRST_SUMMARY_SECONDS,
                 every_seconds: float = SUMMARY_SECONDS):
        self.interval = interval_seconds
        self.every = every_seconds
        self._next_after = first_seconds
        self._reset(now)

    def _reset(self, now: float) -> None:
        self._started = now
        self._rounds = _Times()
        self._long_rounds = 0
        self._answered: dict[str, _Times] = {}     # instrument -> reads that returned data
        self._no_data: dict[str, _Times] = {}      # instrument -> reads that returned none

    def device(self, name: str, seconds: float, has_data: bool) -> None:
        """One read of one instrument."""
        self._answered.setdefault(name, _Times())
        self._no_data.setdefault(name, _Times())
        (self._answered if has_data else self._no_data)[name].add(seconds)

    def round(self, seconds: float) -> None:
        """One round: every instrument read once."""
        self._rounds.add(seconds)
        if seconds > self.interval:
            self._long_rounds += 1

    def due(self, now: float) -> bool:
        return now - self._started >= self._next_after - DUE_EARLY_SECONDS

    def summary(self, now: float) -> list[str]:
        """The log lines for the period up to `now` (none without rounds); then start anew."""
        lines: list[str] = []
        if self._rounds.count:
            minutes = max(1, round((now - self._started) / 60))
            r = self._rounds
            lines.append(
                f"read times, last {minutes} min: a round of all instruments took "
                f"avg {_ms(r.average)}, slowest {_ms(r.slowest)}; longer than the "
                f"{_s(self.interval)} sample interval: {self._long_rounds} of "
                f"{_count(r.count, 'round')}")
            for name in self._answered:
                ok, bad = self._answered[name], self._no_data[name]
                if ok.count:
                    line = (f"read times: {name} avg {_ms(ok.average)}, slowest "
                            f"{_ms(ok.slowest)} ({_count(ok.count, 'read')})")
                    if bad.count:
                        line += (f"; without data: {_count(bad.count, 'read')}, slowest "
                                 f"{_ms(bad.slowest)}")
                else:
                    line = (f"read times: {name} no data in {_count(bad.count, 'read')}, "
                            f"slowest {_ms(bad.slowest)}")
                lines.append(line)
        self._next_after = self.every
        self._reset(now)
        return lines
