"""Health alerts: each condition raised once, cleared once after it has recovered.

The clock is the ``now`` every pass is handed, so a test walks minutes forward without
sleeping; the deliveries go to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.config import Settings
from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db

HOOK = "http://hooks.test/health"
#: every check off; each test switches on the one it is about
OFF = {
    "health_recorder_silent_minutes": 0,
    "health_ingest_lag_minutes": 0,
    "health_stt_backlog_minutes": 0,
    "health_backup_max_age_hours": 0,
    "health_failed_jobs": 0,
}


def make_settings(tmp_path: Path, **kw) -> Settings:  # noqa: ANN003
    values = {**OFF, **kw}
    values.setdefault("backup_dir", str(tmp_path / "backups"))
    return Settings(
        _env_file=None,
        database_url=TEST_DATABASE_URL,
        audio_root=tmp_path,
        tz="America/Winnipeg",
        public_base_url="http://keyup.test",
        **values,
    )


class Hooks:
    """A webhook receiver: every payload it was sent, in order."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(request.content))
        return httpx.Response(204)


def health_rule(session, *, pattern: str | None = None, name: str = "health"):  # noqa: ANN001, ANN201
    from app.models import AlertRule

    row = AlertRule(
        name=name,
        kind="health",
        pattern=pattern,
        channels=["webhook"],
        channel_config={"webhook": {"url": HOOK}},
    )
    session.add(row)
    session.commit()
    return row


def activity_rows(session):  # noqa: ANN001, ANN201
    from app.models import ActivityEvent

    return list(
        session.scalars(
            select(ActivityEvent).where(ActivityEvent.kind == "system.health").order_by(ActivityEvent.id)
        )
    )


def seed_call(session, recorded_at: datetime):  # noqa: ANN001, ANN201
    from app.models import Call, System, Talkgroup

    system = session.scalar(select(System).where(System.name == "Example System"))
    if system is None:
        system = System(name="Example System")
        session.add(system)
        session.flush()
    talkgroup = session.scalar(select(Talkgroup).where(Talkgroup.tgid == 1011))
    if talkgroup is None:
        talkgroup = Talkgroup(system_id=system.id, tgid=1011, alias="EC LAW 1", category="law")
        session.add(talkgroup)
        session.flush()
    call = Call(
        system_id=system.id,
        talkgroup_id=talkgroup.id,
        talkgroup_ids=[1011],
        recorded_at=recorded_at,
        started_at=recorded_at - timedelta(seconds=4),
        started_local=(recorded_at - timedelta(seconds=4)).replace(tzinfo=None),
        ended_at=recorded_at,
        duration_s=Decimal("4.000"),
        file_path=f"1011/{recorded_at.timestamp()}.mp3",
        file_name="call.mp3",
    )
    session.add(call)
    session.commit()
    return call


# --------------------------------------------------------------------------------------
# recorder silent
# --------------------------------------------------------------------------------------


def test_a_silent_hot_recorder_is_raised_once_and_cleared_after_recovery(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import RECOVERY, check
    from app.models import HealthCondition, Recorder

    now = datetime.now(UTC)
    hot = Recorder(
        instance_id="recorder-a", label="recorder-a", standby="hot", reported_at=now - timedelta(minutes=9)
    )
    # a warm spare (the laptop) and a cold bench box that are just as quiet: never alerted
    session.add_all(
        [
            hot,
            Recorder(instance_id="laptop", standby="warm", reported_at=now - timedelta(hours=3)),
            Recorder(instance_id="bench", standby="cold", reported_at=now - timedelta(days=3)),
        ]
    )
    session.commit()
    settings = make_settings(tmp_path, health_recorder_silent_minutes=5)
    hooks = Hooks()
    health_rule(session)

    first = check(session, settings, now=now, client=hooks.client)
    assert [(t.observation.key, t.state) for t in first] == [("recorder_silent:recorder-a", "raised")]
    # still silent a minute later, and two minutes after that: nothing new
    assert check(session, settings, now=now + timedelta(minutes=1), client=hooks.client) == []
    assert check(session, settings, now=now + timedelta(minutes=3), client=hooks.client) == []

    # it reports again — but a clear waits for RECOVERY of steady health
    hot.reported_at = now + timedelta(minutes=4)
    session.commit()
    assert check(session, settings, now=now + timedelta(minutes=4), client=hooks.client) == []
    row = session.get(HealthCondition, "recorder_silent:recorder-a")
    assert row.active and row.good_since is not None

    hot.reported_at = now + RECOVERY + timedelta(minutes=4)
    session.commit()
    cleared = check(session, settings, now=now + RECOVERY + timedelta(minutes=4), client=hooks.client)
    assert [(t.observation.key, t.state) for t in cleared] == [("recorder_silent:recorder-a", "cleared")]
    session.refresh(row)
    assert not row.active and row.cleared_at is not None

    assert [(p["state"], p["check"], p["key"]) for p in hooks.sent] == [
        ("raised", "recorder_silent", "recorder_silent:recorder-a"),
        ("cleared", "recorder_silent", "recorder_silent:recorder-a"),
    ]
    assert hooks.sent[0]["title"] == "Keyup: recorder silent (recorder-a)"
    assert hooks.sent[1]["title"].startswith("Keyup: recovered")
    assert [(e.level, e.meta["state"]) for e in activity_rows(session)] == [
        ("error", "raised"),
        ("info", "cleared"),
    ]


def test_a_relapse_inside_the_recovery_window_is_not_a_second_alert(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import Recorder

    now = datetime.now(UTC)
    hot = Recorder(instance_id="recorder-a", standby="hot", reported_at=now - timedelta(minutes=9))
    session.add(hot)
    session.commit()
    settings = make_settings(tmp_path, health_recorder_silent_minutes=5)

    assert len(check(session, settings, now=now)) == 1
    hot.reported_at = now + timedelta(minutes=1)  # back …
    session.commit()
    assert check(session, settings, now=now + timedelta(minutes=1)) == []
    # … and gone again before RECOVERY elapsed: still the one alert, nothing new
    assert check(session, settings, now=now + timedelta(minutes=8)) == []
    assert [e.meta["state"] for e in activity_rows(session)] == ["raised"]


def test_the_state_survives_a_worker_restart(session, tmp_path) -> None:  # noqa: ANN001
    """The memory is the table, not the process: a fresh pass does not raise again."""
    from app.db import SessionLocal
    from app.health import check
    from app.models import Recorder

    now = datetime.now(UTC)
    session.add(Recorder(instance_id="recorder-a", standby="hot", reported_at=now - timedelta(minutes=30)))
    session.commit()
    settings = make_settings(tmp_path, health_recorder_silent_minutes=5)
    assert len(check(session, settings, now=now)) == 1

    other = SessionLocal()
    try:
        assert check(other, settings, now=now + timedelta(minutes=1)) == []
    finally:
        other.close()


# --------------------------------------------------------------------------------------
# ingest lag, transcription backlog, backups
# --------------------------------------------------------------------------------------


def test_ingest_lag_ignores_a_clock_running_ahead(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check

    now = datetime.now(UTC)
    seed_call(session, now - timedelta(minutes=45))
    seed_call(session, now + timedelta(hours=2))  # a recorder whose clock is two hours fast
    settings = make_settings(tmp_path, health_ingest_lag_minutes=20)

    raised = check(session, settings, now=now)
    assert [(t.observation.key, t.state) for t in raised] == [("ingest_lag", "raised")]
    assert raised[0].observation.value == pytest.approx(45.0, abs=0.2)

    seed_call(session, now + timedelta(minutes=1))
    assert check(session, settings, now=now + timedelta(minutes=1)) == []  # recovering
    cleared = check(session, settings, now=now + timedelta(minutes=7))
    assert [t.state for t in cleared] == ["cleared"]


def test_an_empty_archive_is_not_an_ingest_outage(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import HealthCondition

    assert check(session, make_settings(tmp_path, health_ingest_lag_minutes=20)) == []
    assert session.scalars(select(HealthCondition)).all() == []


def test_stt_backlog_counts_live_and_parked_jobs_and_never_the_backlog_band(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import TranscriptionJob
    from app.stt.worker import PARKED_BACKEND_UNAVAILABLE

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_stt_backlog_minutes=30)
    old = seed_call(session, now - timedelta(hours=3))
    # a migration's worth of backlog, hours old: the normal state, not an alert
    session.add(TranscriptionJob(call_id=old.id, priority=600, scheduled_at=now - timedelta(hours=3)))
    # a live job retried into the future is not due yet
    retry = seed_call(session, now - timedelta(hours=2))
    session.add(TranscriptionJob(call_id=retry.id, priority=100, scheduled_at=now + timedelta(minutes=5)))
    session.commit()
    assert check(session, settings, now=now) == []

    # an STT outage parks the live jobs instead of leaving them queued
    parked = seed_call(session, now - timedelta(minutes=50))
    session.add(
        TranscriptionJob(
            call_id=parked.id,
            priority=100,
            status="failed",
            parked_reason=PARKED_BACKEND_UNAVAILABLE,
            scheduled_at=now - timedelta(minutes=45),
        )
    )
    session.commit()
    raised = check(session, settings, now=now)
    assert [(t.observation.key, t.state) for t in raised] == [("stt_backlog", "raised")]
    assert raised[0].observation.value == pytest.approx(45.0, abs=0.2)


def test_an_audio_backup_that_stopped_is_raised_once_one_has_run(session, tmp_path) -> None:  # noqa: ANN001
    """Most installs have no second disk to copy to, so only a copy that stopped is news."""
    from app.health import check
    from app.models import HealthCondition

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_backup_max_age_hours=30)
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "keyup-20260923T021500Z.json").write_text("{}")
    assert check(session, settings, now=now) == []
    assert session.get(HealthCondition, "audio_backup_stale") is None

    marker = backups / "audio-backup.json"
    marker.write_text("{}")
    assert check(session, settings, now=now) == []

    stamp = (now - timedelta(hours=40)).timestamp()
    os.utime(marker, (stamp, stamp))
    raised = check(session, settings, now=now)
    assert [(t.observation.check, t.state) for t in raised] == [("audio_backup_stale", "raised")]
    assert "40 h old" in raised[0].observation.message


def test_the_audio_backup_script_marks_only_a_finished_copy(tmp_path) -> None:  # noqa: ANN001
    import shutil
    import subprocess

    if shutil.which("rsync") is None:
        pytest.skip("rsync is not installed")
    script = Path(__file__).resolve().parents[2] / "deploy/backup/keyup-audio-backup.sh"
    root, target, marks = tmp_path / "audio", tmp_path / "copy", tmp_path / "marks"
    (root / "day").mkdir(parents=True)
    marks.mkdir()
    (root / "day" / "a.mp3").write_bytes(b"original")
    (root / "day" / "a.proc.mp3").write_bytes(b"processed")
    env = {
        **os.environ,
        "KEYUP_AUDIO_ROOT": str(root),
        "KEYUP_AUDIO_BACKUP_TARGET": str(target),
        "KEYUP_BACKUP_DIR": str(marks),
        "KEYUP_AUDIO_BACKUP_LOCK": str(tmp_path / "lock"),
    }

    def run(*args: str, **extra: str) -> int:
        command = ["bash", str(script), *args]
        return subprocess.run(command, env={**env, **extra}, capture_output=True, check=False).returncode

    assert run("--dry-run") == 0
    assert run(KEYUP_AUDIO_BACKUP_TARGET="/proc/nowhere") != 0
    assert list(marks.iterdir()) == []
    assert run() == 0
    assert [p.name for p in (target / "day").iterdir()] == ["a.mp3"]
    assert "finished_at" in json.loads((marks / "audio-backup.json").read_text())


def test_backup_age_comes_from_the_newest_manifest(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import HealthCondition

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_backup_max_age_hours=30)
    # not mounted here: the check is skipped, not failed
    assert check(session, settings, now=now) == []
    assert session.get(HealthCondition, "backup_stale") is None

    backups = tmp_path / "backups"
    backups.mkdir()
    raised = check(session, settings, now=now)
    assert [t.state for t in raised] == ["raised"]
    assert "no database backup" in raised[0].observation.message

    manifest = backups / "keyup-20260923T021500Z.json"
    manifest.write_text("{}")
    stamp = (now - timedelta(hours=2)).timestamp()
    os.utime(manifest, (stamp, stamp))
    # a drill report is newer, but it is not a backup
    drill = backups / "keyup-20260923T021500Z.drill.json"
    drill.write_text("{}")
    assert check(session, settings, now=now) == []
    row = session.get(HealthCondition, "backup_stale")
    assert row.active and row.value == pytest.approx(2.0, abs=0.1)
    assert [t.state for t in check(session, settings, now=now + timedelta(minutes=6))] == ["cleared"]

    old = (now - timedelta(hours=40)).timestamp()
    os.utime(manifest, (old, old))
    again = check(session, settings, now=now + timedelta(minutes=7))
    assert [t.state for t in again] == ["raised"]


# --------------------------------------------------------------------------------------
# delivery and bookkeeping
# --------------------------------------------------------------------------------------


def test_a_rule_hears_only_the_checks_it_lists(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import Notification

    now = datetime.now(UTC)
    seed_call(session, now - timedelta(minutes=45))
    everything = health_rule(session, name="everything")
    recorders_only = health_rule(session, name="recorders", pattern="recorder_silent")
    hooks = Hooks()
    check(session, make_settings(tmp_path, health_ingest_lag_minutes=20), now=now, client=hooks.client)

    assert [p["key"] for p in hooks.sent] == ["ingest_lag"]
    rows = list(session.scalars(select(Notification)))
    assert [(n.rule_id, n.ok, n.call_id, n.severity) for n in rows] == [(everything.id, True, None, "error")]
    assert recorders_only.last_fired_at is None


def test_switching_a_check_off_retires_its_alert_without_a_delivery(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import HealthCondition

    now = datetime.now(UTC)
    seed_call(session, now - timedelta(minutes=45))
    hooks = Hooks()
    health_rule(session)
    check(session, make_settings(tmp_path, health_ingest_lag_minutes=20), now=now, client=hooks.client)
    assert len(hooks.sent) == 1

    assert check(session, make_settings(tmp_path), now=now + timedelta(minutes=1), client=hooks.client) == []
    assert len(hooks.sent) == 1
    assert session.get(HealthCondition, "ingest_lag") is None
    assert [e.meta["state"] for e in activity_rows(session)] == ["raised", "retired"]


def test_a_failed_delivery_is_logged_and_the_state_still_moves(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import HealthCondition, Notification

    now = datetime.now(UTC)
    seed_call(session, now - timedelta(minutes=45))
    health_rule(session)
    broken = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    check(session, make_settings(tmp_path, health_ingest_lag_minutes=20), now=now, client=broken)

    assert session.get(HealthCondition, "ingest_lag").active
    (row,) = session.scalars(select(Notification)).all()
    assert row.ok is False and "500" in row.error
    # …and it is not retried as a fresh raise next minute
    assert (
        check(session, make_settings(tmp_path, health_ingest_lag_minutes=20), now=now + timedelta(minutes=1))
        == []
    )


def test_a_raise_nobody_heard_is_sent_again_until_it_gets_through(session, tmp_path) -> None:  # noqa: ANN001
    """An alert relay that was down for the one moment that mattered must not end the story."""
    from app.health import check
    from app.models import Notification

    now = datetime.now(UTC)
    seed_call(session, now - timedelta(minutes=45))
    health_rule(session)
    settings = make_settings(tmp_path, health_ingest_lag_minutes=20)
    tried: list[int] = []

    def refuse(request: httpx.Request) -> httpx.Response:  # noqa: ARG001
        tried.append(len(tried))
        return httpx.Response(500)

    broken = httpx.Client(transport=httpx.MockTransport(refuse))
    hooks = Hooks()
    for minute in range(31):
        check(session, settings, now=now + timedelta(minutes=minute), client=broken)
    (row,) = session.scalars(select(Notification)).all()
    assert row.ok is False, "one row per alert, however often it is tried"
    assert tried == [0, 1, 2], "the raise, then every 15 minutes rather than every pass"

    assert check(session, settings, now=now + timedelta(minutes=44), client=hooks.client) == []
    assert hooks.sent == []
    check(session, settings, now=now + timedelta(minutes=45), client=hooks.client)
    assert [p["state"] for p in hooks.sent] == ["raised"]
    assert "90 min" in hooks.sent[0]["message"], "what is true now, not what was true then"
    session.refresh(row)
    assert (row.ok, row.error) == (True, None)
    check(session, settings, now=now + timedelta(minutes=60), client=hooks.client)
    assert len(hooks.sent) == 1


def test_only_the_channel_that_failed_is_retried_and_never_after_recovery(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import AlertRule

    now = datetime.now(UTC)
    old = seed_call(session, now - timedelta(minutes=45))
    health_rule(session, name="good")
    bad = AlertRule(
        name="bad", kind="health", channels=["webhook"], channel_config={"webhook": {"url": f"{HOOK}/down"}}
    )
    session.add(bad)
    session.commit()
    tried: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        tried.append(request.url.path)
        return httpx.Response(503 if request.url.path.endswith("/down") else 204)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = make_settings(tmp_path, health_ingest_lag_minutes=20)
    check(session, settings, now=now, client=client)
    check(session, settings, now=now + timedelta(minutes=15), client=client)
    assert tried == ["/health", "/health/down", "/health/down"]

    old.recorded_at = now + timedelta(minutes=30)  # calls are arriving again
    session.commit()
    check(session, settings, now=now + timedelta(minutes=30), client=client)
    assert len(tried) == 3, "good now: there is nothing left to warn about"


def test_an_unreadable_backup_directory_is_raised_not_skipped(session, tmp_path) -> None:  # noqa: ANN001
    """Mounted with the wrong owner or mode, the check must say so rather than go quiet."""
    from app.health import check

    backups = tmp_path / "backups"
    backups.mkdir()
    backups.chmod(0o000)
    try:
        if os.access(backups, os.R_OK):  # pragma: no cover - running as root
            pytest.skip("root reads any directory")
        raised = check(session, make_settings(tmp_path, health_backup_max_age_hours=30))
    finally:
        backups.chmod(0o755)
    assert [t.state for t in raised] == ["raised"]
    assert "cannot read the backup directory" in raised[0].observation.message


# --------------------------------------------------------------------------------------
# failed work
# --------------------------------------------------------------------------------------


def _failures(session, kind: str, count: int, at: datetime, **kw) -> None:  # noqa: ANN001, ANN003
    """``count`` rows of one queue that failed at ``at``."""
    from app.models import AudioJob, CallExport, TranscriptionJob, WebhookDelivery

    for n in range(count):
        call = seed_call(session, at + timedelta(milliseconds=n))
        if kind == "stt":
            row = TranscriptionJob(call_id=call.id, status="failed", finished_at=at, **kw)
        elif kind == "audio":
            row = AudioJob(call_id=call.id, status="failed", finished_at=at, **kw)
        elif kind == "export":
            row = CallExport(call_id=call.id, service="openmhz", status="failed", updated_at=at, **kw)
        else:
            row = WebhookDelivery(
                event="call.stored", subject_id=call.id, payload={}, status="failed", updated_at=at, **kw
            )
        session.add(row)
    session.commit()


@pytest.mark.parametrize("kind", ["stt", "audio", "export", "webhook"])
def test_recent_failures_are_raised_and_old_parked_ones_are_not(session, tmp_path, kind) -> None:  # noqa: ANN001
    from app.health import check

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_failed_jobs=5, health_failed_window_hours=24)
    _failures(session, kind, 30, now - timedelta(days=9))  # parked weeks ago: history
    _failures(session, kind, 4, now - timedelta(hours=1))
    assert check(session, settings, now=now) == []

    _failures(session, kind, 1, now - timedelta(minutes=5))
    (raised,) = check(session, settings, now=now)
    assert (raised.observation.key, raised.state) == (f"{kind}_failed", "raised")
    assert raised.observation.value == 5
    assert "5 " in raised.message and "24 h" in raised.message

    # A day after the last failure it clears by itself, with every row still there.
    later = now + timedelta(hours=25)
    check(session, settings, now=later)
    (cleared,) = check(session, settings, now=later + timedelta(minutes=6))
    assert (cleared.observation.key, cleared.state) == (f"{kind}_failed", "cleared")


def test_a_count_sitting_on_the_threshold_does_not_flap(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import AudioJob, HealthCondition

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_failed_jobs=10)
    _failures(session, "audio", 10, now - timedelta(hours=1))
    assert len(check(session, settings, now=now)) == 1
    for job in session.scalars(select(AudioJob).limit(4)):
        job.status = "done"
    session.commit()
    check(session, settings, now=now + timedelta(minutes=1))
    assert session.get(HealthCondition, "audio_failed").good_since is None, "6 of 10 is not recovered"
    for job in session.scalars(select(AudioJob).where(AudioJob.status == "failed").limit(2)):
        job.status = "done"
    session.commit()
    check(session, settings, now=now + timedelta(minutes=2))
    assert session.get(HealthCondition, "audio_failed").good_since is not None


def test_jobs_parked_by_an_outage_are_the_backlog_checks_business(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.stt.worker import PARKED_BACKEND_UNAVAILABLE

    now = datetime.now(UTC)
    _failures(session, "stt", 20, now, parked_reason=PARKED_BACKEND_UNAVAILABLE)
    assert check(session, make_settings(tmp_path, health_failed_jobs=5), now=now) == []


def test_a_webhook_endpoint_that_is_down_is_raised_before_anything_is_given_up(session, tmp_path) -> None:  # noqa: ANN001
    """Deliveries are parked after a day; an operator should not have to wait for that."""
    from app.health import check
    from app.models import WebhookDelivery

    now = datetime.now(UTC)
    on = make_settings(
        tmp_path, health_failed_jobs=5, webhook_url="https://cad.example.test/hook", webhook_events="call.stored"
    )
    for n in range(3):
        session.add(
            WebhookDelivery(
                event="call.stored", subject_id=n, payload={}, attempts=3 if n == 0 else 0,
                created_at=now - timedelta(minutes=40), updated_at=now,
            )
        )
    session.commit()
    off = make_settings(tmp_path, health_failed_jobs=5)
    assert check(session, off, now=now) == [], "webhooks switched off: a leftover queue is no alarm"

    (raised,) = check(session, on, now=now)
    assert raised.observation.key == "webhook_failed"
    assert "3 deliveries" in raised.message
    assert "example.test" not in raised.message  # /api/status is an open read

    # One got through: whatever is still waiting, the endpoint is up.
    session.add(
        WebhookDelivery(
            event="call.stored", payload={}, status="delivered", created_at=now, delivered_at=now, updated_at=now
        )
    )
    session.commit()
    check(session, on, now=now + timedelta(minutes=1))
    assert [t.state for t in check(session, on, now=now + timedelta(minutes=7))] == ["cleared"]


# --------------------------------------------------------------------------------------
# what is not an outage, and an alert the worker did not live to send
# --------------------------------------------------------------------------------------


def test_an_alert_the_worker_died_sending_is_sent_after_the_restart(session, tmp_path) -> None:  # noqa: ANN001
    """The condition is committed as raised first; the alert must be on record by then too."""
    from app.health import check
    from app.models import Notification

    now = datetime.now(UTC)
    seed_call(session, now - timedelta(minutes=45))
    health_rule(session)
    settings = make_settings(tmp_path, health_ingest_lag_minutes=20)

    class Killed(BaseException):
        """Not an Exception: nothing on the delivery path may catch it, as with SIGKILL."""

    def die(request: httpx.Request) -> httpx.Response:
        raise Killed

    with pytest.raises(Killed):
        check(session, settings, now=now, client=httpx.Client(transport=httpx.MockTransport(die)))
    session.rollback()
    (row,) = session.scalars(select(Notification)).all()
    assert row.ok is False and row.error

    hooks = Hooks()
    check(session, settings, now=now + timedelta(minutes=1), client=hooks.client)
    assert hooks.sent == [], "it may have gone out: not at once"
    check(session, settings, now=now + timedelta(minutes=16), client=hooks.client)
    assert [p["state"] for p in hooks.sent] == ["raised"]


def _parked(session, now, *, requeues: int, scheduled: int, finished: int) -> None:  # noqa: ANN001
    from app.models import TranscriptionJob
    from app.stt.worker import PARKED_BACKEND_UNAVAILABLE

    call = seed_call(session, now - timedelta(minutes=scheduled + 1, seconds=requeues))
    session.add(
        TranscriptionJob(
            call_id=call.id,
            priority=100,
            status="failed",
            parked_reason=PARKED_BACKEND_UNAVAILABLE,
            outage_requeues=requeues,
            scheduled_at=now - timedelta(minutes=scheduled),
            finished_at=now - timedelta(minutes=finished),
        )
    )
    session.commit()


def test_one_job_waiting_out_its_requeue_delay_is_not_a_backlog(session, tmp_path) -> None:  # noqa: ANN001
    """Its third automatic requeue waits 30 minutes on purpose, whatever the servers do."""
    from app.health import check

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_stt_backlog_minutes=30)
    _parked(session, now, requeues=2, scheduled=33, finished=31)
    assert check(session, settings, now=now) == []


def test_a_job_long_past_its_requeue_delay_is_a_backlog(session, tmp_path) -> None:  # noqa: ANN001
    """Nothing requeues it while no backend is healthy: that is the outage."""
    from app.health import check

    now = datetime.now(UTC)
    settings = make_settings(tmp_path, health_stt_backlog_minutes=30)
    _parked(session, now, requeues=2, scheduled=75, finished=70)
    (raised,) = check(session, settings, now=now)
    assert raised.observation.key == "stt_backlog"
    assert raised.observation.value == pytest.approx(40.0, abs=0.2)


def test_a_delivery_the_receiver_chokes_on_is_not_a_dead_endpoint(session, tmp_path) -> None:  # noqa: ANN001
    """On a quiet night nothing else is sent, so "nothing accepted" proves nothing."""
    from app.health import check
    from app.models import WebhookDelivery

    now = datetime.now(UTC)
    settings = make_settings(
        tmp_path, health_failed_jobs=5, webhook_url="https://cad.example.test/hook", webhook_events="call.stored"
    )

    def refused(n: int, error: str = "refused 5 times: HTTP 500: no") -> None:
        session.add(
            WebhookDelivery(
                event="call.stored", subject_id=n, payload={}, attempts=5, last_error=error,
                created_at=now - timedelta(minutes=40), updated_at=now,
            )
        )  # fmt: skip
        session.commit()

    refused(1)
    refused(2)
    assert check(session, settings, now=now) == []
    refused(3)  # as many as make the delivery loop itself call it the receiver
    assert [t.observation.key for t in check(session, settings, now=now)] == ["webhook_failed"]


def test_one_delivery_that_met_no_answer_is_a_dead_endpoint(session, tmp_path) -> None:  # noqa: ANN001
    from app.health import check
    from app.models import WebhookDelivery

    now = datetime.now(UTC)
    settings = make_settings(
        tmp_path, health_failed_jobs=5, webhook_url="https://cad.example.test/hook", webhook_events="call.stored"
    )
    session.add(
        WebhookDelivery(
            event="call.stored", subject_id=1, payload={}, attempts=5, last_error="connection refused",
            created_at=now - timedelta(minutes=40), updated_at=now,
        )
    )  # fmt: skip
    session.commit()
    assert [t.observation.key for t in check(session, settings, now=now)] == ["webhook_failed"]
