"""One logger per database: the OS lock on <database>.lock."""
import os
import subprocess
import sys
import threading

import pytest

from aqms_logger.instance_lock import AlreadyRunning, InstanceLock

LOGGER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_second_lock_is_refused_until_the_first_is_released(tmp_path):
    db = str(tmp_path / "logger.db")
    first = InstanceLock(db)
    first.acquire(wait_seconds=0)
    with pytest.raises(AlreadyRunning, match="logger.db"):
        InstanceLock(db).acquire(wait_seconds=0)
    first.release()
    second = InstanceLock(db)
    second.acquire(wait_seconds=0)
    second.release()
    first.release()                                      # releasing twice is harmless


def test_waits_for_a_copy_that_is_stopping(tmp_path):
    db = str(tmp_path / "logger.db")
    first = InstanceLock(db)
    first.acquire(wait_seconds=0)
    threading.Timer(0.3, first.release).start()          # e.g. the service restarting
    second = InstanceLock(db)
    second.acquire(wait_seconds=3, poll_seconds=0.05)
    second.release()


def test_no_stale_lock_after_the_holder_is_killed(tmp_path):
    db = str(tmp_path / "logger.db")
    code = ("import sys, time; from aqms_logger.instance_lock import InstanceLock; "
            "InstanceLock(sys.argv[1]).acquire(wait_seconds=0); print('locked', flush=True); "
            "time.sleep(60)")
    env = dict(os.environ, PYTHONPATH=LOGGER_DIR)
    holder = subprocess.Popen([sys.executable, "-c", code, db], stdout=subprocess.PIPE,
                              text=True, env=env)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(AlreadyRunning):
            InstanceLock(db).acquire(wait_seconds=0)
    finally:
        holder.kill()                                    # like a crash or Task Manager
        holder.wait()
        holder.stdout.close()
    lock = InstanceLock(db)
    lock.acquire(wait_seconds=0)
    lock.release()
