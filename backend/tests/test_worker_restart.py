"""What a worker had in flight when it stopped: given back, recovered, and still announced."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from sqlalchemy import select

from app import worker_presence
from app.audioproc.jobs import AudioProcessWorker, enqueue
from app.config import Settings
from app.db import SessionLocal
from app.models import AlertEvent, AudioJob, Call, CallPage, TranscriptionJob
from app.worker import Worker, _dsn
from app.worker_presence import Presence, dead_owners, owner_name
from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL, requires_db
from tests.test_reconcile import _call
from tests.test_stt_worker import seed_call
from tests.test_tone_pages import entry, page_rule

pytestmark = requires_db

HOLD = """
import sys, time
from app.worker_presence import Presence
presence = Presence(sys.argv[1])
presence.ensure()
print(presence.name, flush=True)
time.sleep(60)
"""


@pytest.fixture
def worker(session, settings):  # noqa: ANN001, ANN201, ARG001
    made = Worker(settings.model_copy(update={"database_url": TEST_DATABASE_URL}))
    yield made
    made.presence.close()


@pytest.fixture
def other_process():  # noqa: ANN201
    """Another worker process, alive until it is killed; yields ``(process, name)``."""
    url = TEST_DATABASE_URL.replace("postgresql+psycopg://", "postgresql://")
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HOLD, url], stdout=subprocess.PIPE, text=True, cwd=BACKEND_DIR,
        env=os.environ,
    )  # fmt: skip
    name = process.stdout.readline().strip()
    assert worker_presence.PROCESS_MARK in name
    yield process, name
    process.kill()
    process.wait(timeout=10)


def running(session, name: str, *, n: int = 0, attempts: int = 0) -> tuple[TranscriptionJob, AudioJob]:  # noqa: ANN001
    """One transcription and one audio job claimed a moment ago by ``name``."""
    call, stt = seed_call(session, file_path=f"held-{n}.mp3")
    call.transcript_status = "running"
    audio = AudioJob(call_id=call.id)
    session.add(audio)
    for job in (stt, audio):
        job.status, job.locked_by, job.attempts, job.max_attempts = "running", name, attempts, 3
        job.locked_at = job.started_at = datetime.now(UTC)
    session.commit()
    return stt, audio


def states(session, *jobs) -> list[tuple[str, int]]:  # noqa: ANN001, ANN002
    session.expire_all()
    return [(job.status, job.attempts) for job in jobs]


def wait_until(predicate, timeout: float = 10.0) -> bool:  # noqa: ANN001
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


# --------------------------------------------------------------------------------------
# whose job is it
# --------------------------------------------------------------------------------------


def test_a_killed_process_is_known_to_be_gone_and_a_live_one_is_not(session, other_process) -> None:  # noqa: ANN001
    process, name = other_process
    running(session, name)
    assert dead_owners(session) == []
    process.send_signal(signal.SIGKILL)
    process.wait(timeout=10)
    assert wait_until(lambda: dead_owners(session) == [name])


def test_a_name_without_a_lock_behind_it_is_never_judged(session) -> None:  # noqa: ANN001
    """An older build's rows: the stale reaper has them, as before."""
    running(session, "host:140212")
    assert dead_owners(session) == []


def test_jobs_carry_the_process_name_only_while_its_lock_is_held(session) -> None:  # noqa: ANN001
    presence = Presence(_dsn(Settings(_env_file=None, database_url=TEST_DATABASE_URL)))
    assert worker_presence.PROCESS_MARK not in owner_name()
    presence.ensure()
    try:
        assert owner_name() == presence.name
        running(session, presence.name)
        assert dead_owners(session) == []  # not even asked about itself
        presence._conn.close()  # noqa: SLF001 - the database restarted
        presence.renew()
        assert presence._conn.execute("SELECT 1").fetchone() == (1,)  # noqa: SLF001
    finally:
        presence.close()
    assert worker_presence.PROCESS_MARK not in owner_name()


# --------------------------------------------------------------------------------------
# startup and shutdown
# --------------------------------------------------------------------------------------


def test_a_starting_worker_takes_back_a_dead_ones_jobs_at_once(session, worker, other_process) -> None:  # noqa: ANN001
    process, alive = other_process
    dead = "gone:1#0badf00d"
    lost = running(session, dead)
    spent = running(session, dead, n=1, attempts=2)
    kept = running(session, alive, n=2)
    call_id, spent_call_id = lost[0].call_id, spent[0].call_id

    worker.recover_jobs()

    assert states(session, *lost) == [("queued", 1), ("queued", 1)]
    assert states(session, *spent) == [("failed", 3), ("failed", 3)]
    assert states(session, *kept) == [("running", 0), ("running", 0)]  # a second worker's, alive
    assert session.get(Call, call_id).transcript_status == "queued"
    assert session.get(Call, spent_call_id).transcript_status == "failed"
    assert "stopped" in lost[0].last_error and "stopped" in lost[1].last_error
    assert process.poll() is None


def test_run_recovers_before_it_claims_anything(worker, monkeypatch) -> None:  # noqa: ANN001
    order: list[str] = []
    names = ("recover_jobs", "start_stt", "start_ingest", "start_listener", "start_audio", "start_exports",
             "start_scheduler", "shutdown")  # fmt: skip
    for name in names:
        monkeypatch.setattr(worker, name, lambda *a, _name=name, **k: order.append(_name))
    worker.stop.set()
    worker.run()
    assert order[0] == "recover_jobs" and order[-1] == "shutdown"


def test_a_stopping_worker_gives_back_what_it_cannot_finish(session, worker, monkeypatch) -> None:  # noqa: ANN001
    """SIGTERM with a request in flight: the jobs are queued again before compose's SIGKILL,
    without the threads having returned and without costing the recordings an attempt."""
    from app import worker as worker_module

    monkeypatch.setattr(worker_module, "SHUTDOWN_GRACE_S", 0.2)
    worker.presence.ensure()
    mine = running(session, worker.presence.name)
    theirs = running(session, "elsewhere:1#11111111", n=1)
    call_id = mine[0].call_id

    hung = threading.Event()
    worker.threads.append(threading.Thread(target=hung.wait, daemon=True))
    worker.threads[0].start()
    stopping = threading.Thread(target=worker.shutdown, daemon=True)
    stopping.start()
    try:
        assert wait_until(lambda: states(session, *mine) == [("queued", 0), ("queued", 0)], 5.0)
        assert stopping.is_alive()  # still waiting for the hung thread
        assert session.get(Call, call_id).transcript_status == "queued"
        assert states(session, *theirs) == [("running", 0), ("running", 0)]
    finally:
        hung.set()
        stopping.join(timeout=10)
    assert not stopping.is_alive()


def test_an_audio_job_reaped_at_its_attempt_cap_is_parked(session) -> None:  # noqa: ANN001
    from app.audioproc.jobs import requeue_stale

    _, job = running(session, "host:1", attempts=1)
    _, last = running(session, "host:1", n=1, attempts=2)
    for row in (job, last):
        row.locked_at = datetime.now(UTC) - timedelta(minutes=45)
    session.commit()
    assert requeue_stale(session) == 2
    assert states(session, job, last) == [("queued", 2), ("failed", 3)]
    assert last.finished_at is not None and last.locked_by is None


# --------------------------------------------------------------------------------------
# the page in flight
# --------------------------------------------------------------------------------------


@pytest.fixture
def page_call(session, tmp_path):  # noqa: ANN001, ANN201
    """A real two-tone recording with a queued audio job, a tone plan and a page rule."""
    from tests.test_audioproc import TestNoSpeechRetention, silence, tone

    settings = Settings(
        _env_file=None, database_url=TEST_DATABASE_URL, audio_root=tmp_path, audio_process_enabled=True
    )
    sound = np.concatenate([silence(0.3), tone(625, 1.0), silence(0.05), tone(750, 2.75), silence(0.4)])
    call = TestNoSpeechRetention.seed(session, settings, sound)
    call.started_at = datetime.now(UTC)
    entry(session, "Riverbend FD", 625.0, 750.0)
    page_rule(session)
    assert enqueue(session, call, settings, force=True) is not None
    session.commit()
    return call, settings


def announced(session) -> list[tuple[str, int]]:  # noqa: ANN001
    return [tuple(row) for row in session.execute(select(AlertEvent.event, AlertEvent.call_id))]


@pytest.mark.parametrize("how", ["killed", "shut down", "reaped"])
def test_a_page_in_flight_at_a_restart_is_still_announced(session, worker, page_call, how) -> None:  # noqa: ANN001
    """The call is past the half hour a page is normally announced within by the time the
    pass runs again: that delay is the worker's, not the call's."""
    from app.audioproc.jobs import requeue_stale

    call, settings = page_call
    job = session.scalars(select(AudioJob).where(AudioJob.call_id == call.id)).one()
    worker.presence.ensure()
    job.status, job.locked_by = "running", {"shut down": worker.presence.name}.get(how, "gone:1#0badf00d")
    job.started_at = job.locked_at = datetime.now(UTC) - timedelta(minutes=35)
    call.started_at = datetime.now(UTC) - timedelta(minutes=36)
    session.commit()

    {"killed": worker.recover_jobs, "shut down": worker.release_jobs, "reaped": lambda: requeue_stale(session)}[
        how
    ]()
    assert AudioProcessWorker(settings=settings, session_factory=SessionLocal).cycle() is True
    session.expire_all()
    assert job.status == "done"
    assert announced(session) == [("call.paged", call.id)]


def test_an_old_call_processed_for_the_first_time_is_not_announced(session, page_call) -> None:  # noqa: ANN001
    call, settings = page_call
    call.started_at = datetime.now(UTC) - timedelta(minutes=36)
    session.commit()
    assert AudioProcessWorker(settings=settings, session_factory=SessionLocal).cycle() is True
    assert announced(session) == []


@pytest.mark.parametrize("primary_pass", ["pending", "done, no tones", "done, paged"])
def test_a_call_that_became_a_copy_during_its_pass_announces_the_page_once(  # noqa: ANN001
    session, page_call, monkeypatch, primary_pass
) -> None:
    """The primary's pass may be over, or may hear no tones in its own recording: what this
    copy heard is announced unless the primary has already announced it."""
    from app.audioproc import jobs
    from app.services import pages

    call, settings = page_call
    primary = _call(session, path="synthetic/primary.mp3")
    meta = {}
    if primary_pass == "done, paged":
        primary.tone_detected = True
        primary.audio_meta = {
            "tones": [{"start_s": 0.3, "end_s": 1.3, "hz": 625.0}, {"start_s": 1.35, "end_s": 4.1, "hz": 750.0}],
            "tone_pattern": "two_tone",
        }
        assert pages.record_pages(session, primary, settings).matched
    session.commit()
    process = jobs.process_file

    def demoted_meanwhile(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        result = process(*args, **kw)
        meta.update(result.meta)
        with SessionLocal() as other:
            other.get(Call, call.id).duplicate_of = primary.id
            other.commit()
        return result

    monkeypatch.setattr(jobs, "process_file", demoted_meanwhile)
    assert AudioProcessWorker(settings=settings, session_factory=SessionLocal).cycle() is True
    session.expire_all()
    assert call.duplicate_of == primary.id
    if primary_pass == "done, paged":
        assert announced(session) == []
        events = set(session.scalars(select(CallPage.event_id)))
        assert events == {primary.id}  # one transmission, one event
        return
    assert announced(session) == [("call.paged", call.id)]
    if primary_pass == "pending":
        # …and the primary's pass, hearing the same page, has nothing to add.
        primary.tone_detected, primary.audio_meta = True, meta
        record = pages.record_pages(session, primary, settings)
        assert record.matched and not pages.should_announce(primary, record)


def test_the_retried_limit_covers_one_round_of_the_stale_reaper() -> None:
    """30 minutes to go stale, then up to 5 for the reaper's tick."""
    from app.audioproc.jobs import STALE_MINUTES
    from app.services.pages import PAGE_RETRIED_MAX_AGE

    assert timedelta(minutes=STALE_MINUTES + 5) < PAGE_RETRIED_MAX_AGE == timedelta(minutes=45)
