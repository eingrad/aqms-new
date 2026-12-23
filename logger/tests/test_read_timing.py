"""Read times: what the log says about how long the instruments take to answer."""
from aqms_logger.read_timing import ReadTimer


def test_first_summary_after_about_ten_minutes_then_every_hour():
    t = ReadTimer(5, now=0.0)
    assert not t.due(540.0) and t.due(595.0)        # the minute end near 10 minutes
    t.summary(595.0)
    # an hour later, even if that minute end came a few seconds sooner (sampling phase)
    assert not t.due(595.0 + 3540.0) and t.due(595.0 + 3597.0)


def test_summary_lines():
    t = ReadTimer(5, now=0.0)
    for seconds in (0.1, 0.3):
        t.device("fidas", 0.04, True)
        t.device("fpi_o3", seconds, True)
        t.round(0.04 + seconds)
    t.device("fidas", 0.05, True)
    t.device("fpi_o3", 1.5, False)                  # did not answer in time
    t.round(6.0)                                     # longer than the 5 s interval
    assert t.summary(3600.0) == [
        "read times, last 60 min: a round of all instruments took avg 2160 ms, slowest "
        "6000 ms; longer than the 5 s sample interval: 1 of 3 rounds",
        "read times: fidas avg 43 ms, slowest 50 ms (3 reads)",
        "read times: fpi_o3 avg 200 ms, slowest 300 ms (2 reads); without data: 1 read, "
        "slowest 1500 ms",
    ]


def test_an_instrument_that_never_answers():
    t = ReadTimer(5, now=0.0)
    t.device("gc", 1.5, False)
    t.round(1.5)
    assert t.summary(60.0)[1] == "read times: gc no data in 1 read, slowest 1500 ms"


def test_each_summary_starts_a_new_period():
    t = ReadTimer(5, now=0.0)
    t.device("fidas", 0.5, True)
    t.round(0.5)
    t.summary(600.0)
    t.device("fidas", 0.1, True)
    t.round(0.1)
    lines = t.summary(4200.0)
    assert lines[0].startswith("read times, last 60 min:") and "1 of" not in lines[0]
    assert lines[1] == "read times: fidas avg 100 ms, slowest 100 ms (1 read)"


def test_no_rounds_no_lines():
    assert ReadTimer(5, now=0.0).summary(30.0) == []
