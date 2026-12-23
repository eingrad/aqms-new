"""Logger entry point.

Continuous mode: sample every `sample_interval_seconds`, average per parameter over each
minute (MinuteAggregator), then at the minute boundary store the 1-minute average to SQLite,
publish over MQTT (store-and-forward), and write the live value to Redis for the dashboard.

`--once`: a single spot read (no averaging) for quick commissioning decode checks.

Unattended start at boot (Windows service):
  - one copy per database: a second copy exits (instance_lock), so a console run cannot
    double up with the service;
  - sampling is paced on the monotonic clock, so Windows setting the PC clock after boot
    neither bursts the polling of the instruments nor pauses it;
  - a minute is stored only if the PC clock is plausible (clock.MinuteGate): never stamped
    before the newest stored minute or with a reset clock.

Every read is timed: about ten minutes after the start, then once an hour and at the stop, the
log shows how long the instruments take to answer ("read times", read_timing.ReadTimer).
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from datetime import datetime, timezone

from . import __version__, forwarder
from .adapters import build_adapter, device_parameters
from .adapters.fpi_tcp import status_parameters as fpi_tcp_status_parameters
from .adapters.synspec_gc import reductions as synspec_gc_reductions
from .aggregator import MinuteAggregator
from .clock import MinuteGate
from .config import load_config
from .instance_lock import AlreadyRunning, InstanceLock
from .live_redis import LivePublisher
from .mqtt_publisher import MqttPublisher
from .read_timing import ReadTimer
from .storage import Storage

log = logging.getLogger("aqms_logger")

_running = True
LOCK_WAIT_SECONDS = 5.0     # wait this long for a copy that is just stopping (service restart)
EXIT_ALREADY_RUNNING = 3


def _configured_parameters(devices) -> list[str]:
    """All parameter names across configured devices (for wide-table columns)."""
    params: list[str] = []
    for d in devices:
        params += device_parameters(d)
    seen, ordered = set(), []
    for p in params:
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return ordered


def _handle_signal(signum, frame):
    global _running
    log.info("signal %s received; shutting down after this minute", signum)
    _running = False


def _print_readings(readings) -> None:
    print(f"\n{'device':<12}{'parameter':<22}{'value':>14}  {'unit':<9}status")
    print("-" * 63)
    for r in readings:
        cell = "(no data)".rjust(14) if r.value is None else f"{r.value:>14.7g}"
        print(f"{r.device:<12}{r.parameter:<22}{cell}  {r.unit:<9}{r.status}")


def _read_all(adapters, ts, timer: ReadTimer | None = None):
    readings = []
    for adapter in adapters:
        started = time.perf_counter()
        got = adapter.read(ts)
        if timer is not None:
            timer.device(adapter.name, time.perf_counter() - started,
                         any(r.value is not None for r in got))
        readings += got
    return readings


def _finalize_minute(minute_dt, averaged, storage, publisher, live, cfg):
    """Store + publish + cache one completed minute's averaged readings."""
    if not averaged:
        return
    storage.insert_readings(averaged)
    valid = sum(1 for r in averaged if r.value is not None)
    log.info("%s: 1-min average — %d params (%d valid) → SQLite", minute_dt.isoformat(),
             len(averaged), valid)
    if publisher is not None:
        forwarder.flush(storage, publisher, cfg.topic)
    live.publish(cfg.station_id, minute_dt, averaged)
    if minute_dt.minute == 0:
        pruned = storage.prune(cfg.retention_days)
        if pruned:
            log.info("pruned %d old synced rows", pruned)


def _log_read_times(timer: ReadTimer) -> None:
    for line in timer.summary(time.monotonic()):
        log.info("%s", line)


def run(config_path: str, once: bool = False, no_mqtt: bool = False) -> None:
    """Run the logger; raises AlreadyRunning if another copy uses the same database."""
    cfg = load_config(config_path)
    log.info("AQMS logger %s starting (pid %d, config %s): station=%s devices=%d sample=%ss "
             "store=1min", __version__, os.getpid(), os.path.abspath(config_path),
             cfg.station_id, len(cfg.devices), cfg.sample_interval_seconds)
    lock = InstanceLock(cfg.sqlite_path)
    lock.acquire(wait_seconds=LOCK_WAIT_SECONDS)
    try:
        _run(cfg, once, no_mqtt)
    finally:
        lock.release()


def _run(cfg, once: bool, no_mqtt: bool) -> None:
    storage = Storage(cfg.sqlite_path)
    storage.ensure_param_columns(_configured_parameters(cfg.devices))

    adapters = []
    for device in cfg.devices:
        try:
            adapters.append(build_adapter(device, cfg.station_id))
        except NotImplementedError as exc:
            log.warning("skipping device %s: %s", device.name, exc)
    if not adapters:
        log.error("no usable devices configured; exiting")
        storage.close()
        return

    publisher = None
    if no_mqtt:
        log.info("MQTT disabled (--no-mqtt): readings are written to SQLite only")
    else:
        # online/offline flag for the server watchdog; not for a --once spot read
        publisher = MqttPublisher(cfg.mqtt, status_topic=None if once else cfg.status_topic,
                                  station_id=cfg.station_id)
        publisher.connect()

    live = LivePublisher(cfg.redis)

    timer = None
    try:
        if once:
            # single spot read (no averaging) for commissioning
            ts = datetime.fromtimestamp((time.time() // 60) * 60, tz=timezone.utc)
            readings = _read_all(adapters, ts)
            storage.insert_readings(readings)
            _print_readings(readings)
            live.publish(cfg.station_id, ts, readings)
            if publisher is not None:
                time.sleep(1.0)  # let the network loop ack
                forwarder.flush(storage, publisher, cfg.topic)
            return

        sample_interval = max(1, cfg.sample_interval_seconds)
        # FPI <GAS>_STATUS and GC_STATUS codes: max per minute, so a calibration anywhere in the
        # minute shows. GC results: last per minute (one result per GC run, never blended).
        gc_last, gc_max = synspec_gc_reductions(cfg.devices)
        agg = MinuteAggregator(cfg.circular_params, cfg.last_params | gc_last,
                               cfg.max_params | fpi_tcp_status_parameters(cfg.devices) | gc_max)
        newest = storage.latest_minute(cfg.station_id)
        gate = MinuteGate(int(newest.timestamp()) if newest else None)
        current_minute = (int(time.time()) // 60) * 60
        next_sample = time.monotonic()
        timer = ReadTimer(sample_interval, time.monotonic())
        while _running:
            now = time.time()
            this_minute = (int(now) // 60) * 60
            if this_minute != current_minute:
                # finalize the minute that just ended (from the samples gathered in it), or
                # the one in progress if the PC clock was set back
                minute_dt = datetime.fromtimestamp(current_minute, tz=timezone.utc)
                averaged = agg.build(minute_dt)
                if gate.accept(current_minute):
                    _finalize_minute(minute_dt, averaged, storage, publisher, live, cfg)
                current_minute = this_minute
                if timer.due(time.monotonic()):
                    _log_read_times(timer)

            started = time.perf_counter()
            readings = _read_all(adapters, datetime.fromtimestamp(now, tz=timezone.utc), timer)
            timer.round(time.perf_counter() - started)
            agg.add(readings)

            # pace on the monotonic clock: a step of the PC clock neither bursts nor pauses the
            # polling; after a slow round (an instrument timing out) go on from now, no catch-up
            next_sample += sample_interval
            if next_sample < time.monotonic() - sample_interval:
                next_sample = time.monotonic()
            while _running and time.monotonic() < next_sample:
                time.sleep(min(0.5, next_sample - time.monotonic()))
    finally:
        for adapter in adapters:
            adapter.close()
        if publisher is not None:
            publisher.close()
        live.close()
        storage.close()
        if timer is not None:
            _log_read_times(timer)                 # the period up to the stop
        log.info("stopped")


def main() -> None:
    parser = argparse.ArgumentParser(description="AQMS station logger")
    parser.add_argument("--config", default="config.yaml", help="path to config.yaml")
    parser.add_argument("--once", action="store_true", help="single spot read + exit (commissioning)")
    parser.add_argument("--no-mqtt", action="store_true",
                        help="do not publish; write to SQLite only (Fidas commissioning)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        run(args.config, once=args.once, no_mqtt=args.no_mqtt)
    except AlreadyRunning as exc:
        log.error("%s", exc)
        sys.exit(EXIT_ALREADY_RUNNING)


if __name__ == "__main__":
    main()
