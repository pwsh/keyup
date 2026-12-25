"""What the worker process is given to run on: log levels, scheduler slack, connections."""

from __future__ import annotations

import logging

from app import log_redact
from app.db import pool_overflow


def test_scheduler_bookkeeping_does_not_bury_the_warnings() -> None:
    """Two INFO lines per run of a five-second job were nine tenths of the worker's log."""
    logger = logging.getLogger("apscheduler.executors.default")
    logger.setLevel(logging.NOTSET)
    log_redact.configure(logging.INFO)
    assert not logger.isEnabledFor(logging.INFO)
    assert logger.isEnabledFor(logging.WARNING)


def test_a_run_that_starts_a_moment_late_still_runs() -> None:
    from app.worker import SCHEDULER_DEFAULTS

    assert SCHEDULER_DEFAULTS["misfire_grace_time"] >= 5


def test_the_pool_grows_with_the_transcription_threads() -> None:
    assert pool_overflow(2) == 10
    assert pool_overflow(12) == 17
