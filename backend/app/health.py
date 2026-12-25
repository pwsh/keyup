"""Health alerts: the things an operator needs to hear about before a listener does.

Every minute the worker calls :func:`check`, which measures a few things and remembers, per
subject, whether each is wrong (``health_conditions``):

``recorder_silent:<instance_id>``
    a **hot** recorder (docs/RECORDERS.md) has not reported for
    ``health_recorder_silent_minutes``.  Warm spares and cold bench boxes are not watched:
    a laptop that is closed is not an outage.  The arbiter's own staleness is a different,
    shorter clock — it decides a failover, this decides whether to wake somebody;
``ingest_lag``
    no call at all has been recorded for ``health_ingest_lag_minutes`` — the same figure
    as the header's lag badge (``GET /api/status/lag``), with a recorder clock running
    ahead of real time ignored;
``stt_backlog``
    the oldest **live-band** transcription job has been due for
    ``health_stt_backlog_minutes`` — counting the jobs an STT outage parked, which leave
    the queue while every backend is failing (:mod:`app.stt.worker`).  Backlog-band work
    (a migration, a repair) is never counted: a big backlog is the normal state;
``backup_stale``
    the newest database-backup manifest ``deploy/backup/keyup-db-backup.sh`` wrote into
    ``BACKUP_DIR`` is older than ``health_backup_max_age_hours``.  Skipped when the
    directory is not mounted into the worker;
``audio_backup_stale``
    ``deploy/backup/keyup-audio-backup.sh`` last finished longer ago than the same limit.
    Only once it has finished at least one copy: it needs a second place to copy to, which
    most installs do not have, and never having had one is not a fault;
``stt_failed``, ``audio_failed``, ``webhook_failed``, ``export_failed``
    ``health_failed_jobs`` or more transcription jobs, audio passes, webhook deliveries or
    exports have failed for good in the last ``health_failed_window_hours``.  Only recent
    failures count, so rows parked long ago do not hold the alarm up for ever; nothing else
    looks at them once they are parked.  Jobs an STT outage parked belong to ``stt_backlog``.
    A delivery is given up only after a day, so ``webhook_failed`` is also raised when the
    endpoint has accepted nothing for :data:`WEBHOOK_DOWN` with deliveries waiting.

Disk space is not here: :mod:`app.disk_watch` has watched it (alert kind
``disk_low``), with thresholds of its own.

**Raised once, cleared once.**  A subject going bad is a *raise*: one ``system.health``
activity row and one delivery on every enabled alert rule of kind ``health``.  Staying bad
is nothing, unless the delivery failed: while a subject is bad, a channel whose last
attempt at it did not get through is tried again every :data:`RESEND_AFTER`.  Coming back is a *clear* —
the same again, saying it recovered — but only after it has stayed good for
:data:`RECOVERY`, so a recorder that drops out twice in a minute is one alert and one
recovery, not four.  A threshold set to 0 switches its check
off; a subject nobody watches any more (the check switched off, a recorder demoted to warm
or deleted) is retired quietly, with an activity line and no delivery.

A ``health`` rule may narrow what it hears: ``pattern`` (or ``filters.checks``) lists the
checks it wants, e.g. ``recorder_silent, ingest_lag``; empty means all of them.  Rule
cooldowns do not apply — the raise/clear pairing already is the rate limit.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app import activity
from app.alerts import CallSummary, deliver, scrub_secrets
from app.config import Settings
from app.ingest.flow import BACKLOG_BAND
from app.models import (
    AlertRule,
    AudioJob,
    Call,
    CallExport,
    HealthCondition,
    Notification,
    Recorder,
    TranscriptionJob,
    WebhookDelivery,
)
from app.runtime_settings import effective_settings

log = logging.getLogger("app.health")

__all__ = [
    "ALERT_EVENT",
    "ALERT_KIND",
    "CHECKS",
    "RECOVERY",
    "RESEND_AFTER",
    "Observation",
    "Transition",
    "active",
    "check",
    "observe",
    "queue_notification",
    "send",
    "unheard",
]

ALERT_KIND = "health"
ALERT_EVENT = "system.health"
ACTIVITY_KIND = "system.health"
CHECKS = (
    "recorder_silent",
    "ingest_lag",
    "stt_backlog",
    "backup_stale",
    "audio_backup_stale",
    "stt_failed",
    "audio_failed",
    "webhook_failed",
    "export_failed",
)

#: How long a raised subject must stay good before it is cleared.  Five minutes: longer
#: than a recorder restart, short enough that "recovered" arrives while it is still news.
RECOVERY = timedelta(minutes=5)

#: A recorder clock this far ahead of ours is ignored by the ingest-lag check, so one box
#: stamping calls in the future cannot hide an outage of every other.
FUTURE_SKEW = timedelta(minutes=5)

#: The webhook endpoint is down when it has accepted nothing for this long while deliveries
#: wait: longer than a consumer's restart, far shorter than the day after which they are lost.
WEBHOOK_DOWN = timedelta(minutes=30)

#: How long an alert that did not get through waits before it is sent again.
RESEND_AFTER = timedelta(minutes=15)

#: The activity level a raise is logged at: recording stopping loses data, the others only
#: delay it or lose a copy of it.
RAISE_LEVEL = {
    "recorder_silent": "error",
    "ingest_lag": "error",
    "stt_backlog": "warn",
    "backup_stale": "warn",
    "audio_backup_stale": "warn",
    "stt_failed": "warn",
    "audio_failed": "warn",
    "webhook_failed": "warn",
    "export_failed": "warn",
}

TITLES = {
    "recorder_silent": "recorder silent",
    "ingest_lag": "no new calls",
    "stt_backlog": "transcription stalled",
    "backup_stale": "database backup overdue",
    "audio_backup_stale": "audio backup overdue",
    "stt_failed": "transcriptions failing",
    "audio_failed": "audio processing failing",
    "webhook_failed": "webhook deliveries failing",
    "export_failed": "exports failing",
}


@dataclass
class Observation:
    """One subject, measured now."""

    key: str
    check: str
    bad: bool
    #: minutes (hours for the backup checks, a count for ``*_failed``); ``None`` when there is
    #: nothing to measure
    value: float | None
    message: str


@dataclass
class Transition:
    """A subject that was raised or cleared by this pass."""

    observation: Observation
    state: str  # "raised" | "cleared"
    raised_at: datetime | None

    @property
    def title(self) -> str:
        what = TITLES.get(self.observation.check, self.observation.check)
        subject = self.observation.key.partition(":")[2]
        where = f" ({subject})" if subject else ""
        if self.state == "cleared":
            return f"Keyup: recovered — {what}{where}"
        return f"Keyup: {what}{where}"

    @property
    def message(self) -> str:
        if self.state == "cleared" and self.raised_at is not None:
            return f"{self.observation.message} (raised {self.raised_at:%Y-%m-%d %H:%M} UTC)"
        return self.observation.message

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": ALERT_KIND,
            "event": ALERT_EVENT,
            "state": self.state,
            "check": self.observation.check,
            "key": self.observation.key,
            "value": self.observation.value,
            "title": self.title,
            "message": self.message,
            "raised_at": self.raised_at.isoformat() if self.raised_at else None,
        }


# --------------------------------------------------------------------------------------
# the measurements
# --------------------------------------------------------------------------------------


def _minutes(delta: timedelta) -> float:
    return round(delta.total_seconds() / 60, 1)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _recorders(session: Session, threshold: int, now: datetime) -> list[Observation]:
    out: list[Observation] = []
    for recorder in session.scalars(select(Recorder).where(Recorder.standby == "hot").order_by(Recorder.id)):
        last = recorder.reported_at or recorder.last_seen_at
        if last is None:
            continue  # never heard from: there is nothing to have lost
        age = _minutes(now - _aware(last))
        name = recorder.label or recorder.instance_id
        bad = age > threshold
        out.append(
            Observation(
                key=f"recorder_silent:{recorder.instance_id}",
                check="recorder_silent",
                bad=bad,
                value=age,
                message=(
                    f"recorder {name} has not reported for {age:.0f} min (threshold {threshold} min)"
                    if bad
                    else f"recorder {name} is reporting (last {age:.1f} min ago)"
                ),
            )
        )
    return out


def _ingest(session: Session, threshold: int, now: datetime) -> list[Observation]:
    last = session.scalar(select(func.max(Call.recorded_at)).where(Call.recorded_at <= now + FUTURE_SKEW))
    if last is None:
        return []  # an empty archive has not stopped, it has not started
    age = max(0.0, _minutes(now - _aware(last)))
    bad = age > threshold
    return [
        Observation(
            key="ingest_lag",
            check="ingest_lag",
            bad=bad,
            value=age,
            message=(
                f"no call recorded for {age:.0f} min (threshold {threshold} min); "
                f"the last was at {_aware(last):%H:%M} UTC"
                if bad
                else f"calls are arriving (newest {age:.1f} min ago)"
            ),
        )
    ]


def _stt(session: Session, threshold: int, now: datetime) -> list[Observation]:
    from app.stt.worker import PARKED_BACKEND_UNAVAILABLE, UNPARK_DELAYS  # noqa: PLC0415 - heavy module

    # A job on a later automatic requeue sits out a delay on purpose (UNPARK_DELAYS, up to 30
    # minutes), so it is late only from the end of it.  Otherwise one recording that keeps
    # failing would pass for an outage.
    late_since = case(
        *(
            (
                (TranscriptionJob.status == "failed") & (TranscriptionJob.outage_requeues == index),
                func.coalesce(TranscriptionJob.finished_at, TranscriptionJob.scheduled_at) + delay,
            )
            for index, delay in enumerate(UNPARK_DELAYS)
            if index > 0
        ),
        else_=TranscriptionJob.scheduled_at,
    )
    oldest = session.scalar(
        select(func.min(late_since)).where(
            TranscriptionJob.priority < BACKLOG_BAND,
            or_(
                (TranscriptionJob.status == "queued") & (TranscriptionJob.scheduled_at <= now),
                (TranscriptionJob.status == "failed")
                & (TranscriptionJob.parked_reason == PARKED_BACKEND_UNAVAILABLE),
            ),
        )
    )
    age = max(0.0, _minutes(now - _aware(oldest))) if oldest is not None else 0.0
    bad = age > threshold
    return [
        Observation(
            key="stt_backlog",
            check="stt_backlog",
            bad=bad,
            value=age,
            message=(
                f"the oldest live transcription job has waited {age:.0f} min (threshold {threshold} min)"
                if bad
                else "live transcription is keeping up"
                + (f" (oldest job {age:.1f} min)" if oldest is not None else "")
            ),
        )
    ]


def newest_backup(directory: Path) -> datetime | None:
    """When the newest backup manifest was written, or ``None`` when there is none."""
    newest: float | None = None
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name
            if not (name.startswith("keyup-") and name.endswith(".json")) or name.endswith(".drill.json"):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            newest = mtime if newest is None else max(newest, mtime)
    return datetime.fromtimestamp(newest, UTC) if newest is not None else None


def _backup(directory: Path, threshold: int, now: datetime) -> list[Observation]:
    if not directory.is_dir():
        return []  # not mounted here: this deployment does not back up through the script
    try:
        newest = newest_backup(directory)
    except OSError as exc:
        # Mounted but unreadable (wrong owner or mode) is a broken check, and a broken
        # check must say so rather than go quiet.
        log.warning("health: cannot read %s: %s", directory, exc)
        return [
            Observation(
                key="backup_stale",
                check="backup_stale",
                bad=True,
                value=None,
                message=f"cannot read the backup directory {directory}: {exc.strerror or exc}",
            )
        ]
    if newest is None:
        return [
            Observation(
                key="backup_stale",
                check="backup_stale",
                bad=True,
                value=None,
                message=f"no database backup in {directory} yet",
            )
        ]
    age = round((now - newest).total_seconds() / 3600, 1)
    bad = age > threshold
    return [
        Observation(
            key="backup_stale",
            check="backup_stale",
            bad=bad,
            value=age,
            message=(
                f"the newest database backup is {age:.0f} h old (threshold {threshold} h)"
                if bad
                else f"the newest database backup is {age:.1f} h old"
            ),
        )
    ]


def _webhook_down(session: Session, settings: Settings, now: datetime) -> str | None:
    """What to say when the endpoint is taking nothing, or ``None``.

    Read from the queue: something has been tried and is still waiting, and nothing at all
    was accepted meanwhile.  On a quiet system that second half proves little, so deliveries
    the receiver answered and refused count only once there are as many different ones as make
    the delivery loop itself call it the receiver (``SUSPECT_ROWS``).
    """
    from app.webhooks import SUSPECT_ROWS, subscribed_events  # noqa: PLC0415 - only this check needs it

    if not subscribed_events(settings):
        return None  # switched off: what is left in the queue is nobody's outage
    since = now - WEBHOOK_DOWN
    pending = WebhookDelivery.status == "pending"
    oldest = session.scalar(
        select(func.min(WebhookDelivery.created_at)).where(pending, WebhookDelivery.attempts > 0)
    )
    if oldest is None or _aware(oldest) > since:
        return None
    tried, refused = session.execute(
        select(
            func.count(),
            func.count().filter(WebhookDelivery.last_error.regexp_match(r"^refused \d+ times: ")),
        ).where(pending, WebhookDelivery.attempts > 0)
    ).one()
    if tried == refused < SUSPECT_ROWS:
        return None
    if session.scalar(
        select(WebhookDelivery.id)
        .where(WebhookDelivery.status == "delivered", WebhookDelivery.updated_at >= since)
        .limit(1)
    ):
        return None
    waiting = session.scalar(select(func.count()).select_from(WebhookDelivery).where(pending)) or 0
    return (
        f"the webhook endpoint has accepted nothing for {WEBHOOK_DOWN.seconds // 60} min or more; "
        f"{waiting} deliveries are waiting, the oldest for {_minutes(now - _aware(oldest)):.0f} min"
    )


def _failed(session: Session, settings: Settings, now: datetime) -> list[Observation]:
    """The four queues whose failures nobody is told about otherwise."""
    from app.stt.worker import PARKED_BACKEND_UNAVAILABLE  # noqa: PLC0415 - heavy module

    threshold = settings.health_failed_jobs
    hours = settings.health_failed_window_hours
    since = now - timedelta(hours=hours)
    queues: tuple[tuple[str, str, Any, tuple[Any, ...]], ...] = (
        (
            "stt_failed",
            "transcription jobs",
            TranscriptionJob,
            (
                TranscriptionJob.finished_at >= since,
                TranscriptionJob.parked_reason.is_distinct_from(PARKED_BACKEND_UNAVAILABLE),
            ),
        ),
        ("audio_failed", "audio passes", AudioJob, (AudioJob.finished_at >= since,)),
        (
            "webhook_failed",
            "webhook deliveries",
            WebhookDelivery,
            (WebhookDelivery.updated_at >= since,),
        ),
        ("export_failed", "exports", CallExport, (CallExport.updated_at >= since,)),
    )
    out: list[Observation] = []
    for key, what, model, recent in queues:
        count = int(
            session.scalar(
                select(func.count()).select_from(model).where(model.status == "failed", *recent)
            )
            or 0
        )
        row = session.get(HealthCondition, key)
        # Once raised it holds down to half the threshold, so a count that sits on the line
        # is one alert and not one an hour.
        limit = threshold // 2 + 1 if row is not None and row.active else threshold
        bad = count >= limit
        message = f"{count} {what} failed in the last {hours} h"
        if bad:
            message += f" (threshold {threshold})"
        if key == "webhook_failed" and (down := _webhook_down(session, settings, now)):
            bad = True
            message = down if count < limit else f"{message}; {down}"
        out.append(Observation(key=key, check=key, bad=bad, value=float(count), message=message))
    return out


#: What ``keyup-audio-backup.sh`` writes beside the database manifests when a copy finishes.
AUDIO_BACKUP_MARKER = "audio-backup.json"


def _audio_backup(directory: Path, threshold: int, now: datetime) -> list[Observation]:
    try:
        finished = datetime.fromtimestamp((directory / AUDIO_BACKUP_MARKER).stat().st_mtime, UTC)
    except OSError:
        return []  # never run here; a directory that cannot be read is `backup_stale`'s to report
    age = round((now - finished).total_seconds() / 3600, 1)
    bad = age > threshold
    return [
        Observation(
            key="audio_backup_stale",
            check="audio_backup_stale",
            bad=bad,
            value=age,
            message=(
                f"the last finished audio backup is {age:.0f} h old (threshold {threshold} h)"
                if bad
                else f"the last finished audio backup is {age:.1f} h old"
            ),
        )
    ]


def observe(session: Session, settings: Settings, now: datetime) -> list[Observation]:
    """Every subject every switched-on check watches, measured now."""
    out: list[Observation] = []
    if settings.health_recorder_silent_minutes > 0:
        out += _recorders(session, settings.health_recorder_silent_minutes, now)
    if settings.health_ingest_lag_minutes > 0:
        out += _ingest(session, settings.health_ingest_lag_minutes, now)
    if settings.health_stt_backlog_minutes > 0:
        out += _stt(session, settings.health_stt_backlog_minutes, now)
    if settings.health_backup_max_age_hours > 0:
        out += _backup(Path(settings.backup_dir), settings.health_backup_max_age_hours, now)
        out += _audio_backup(Path(settings.backup_dir), settings.health_backup_max_age_hours, now)
    if settings.health_failed_jobs > 0:
        out += _failed(session, settings, now)
    return out


# --------------------------------------------------------------------------------------
# the worker's pass
# --------------------------------------------------------------------------------------


def check(
    session: Session,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    client: httpx.Client | None = None,
) -> list[Transition]:
    """Measure, update ``health_conditions``, log and deliver what changed; commit."""
    settings = effective_settings(session, base=settings)
    now = now or datetime.now(UTC)
    observations = observe(session, settings, now)
    rows = {row.key: row for row in session.scalars(select(HealthCondition).with_for_update())}
    seen: set[str] = set()
    transitions: list[Transition] = []
    #: raised by an earlier pass and bad now: told already, or still to be told
    standing: list[Transition] = []

    for obs in observations:
        seen.add(obs.key)
        row = rows.get(obs.key)
        if row is None:
            row = HealthCondition(key=obs.key, check=obs.check, active=False)
            session.add(row)
        row.checked_at = now
        row.value = obs.value
        row.message = obs.message
        if obs.bad:
            row.good_since = None
            if not row.active:
                row.active = True
                row.raised_at = now
                row.cleared_at = None
                transitions.append(Transition(obs, "raised", now))
            else:
                standing.append(Transition(obs, "raised", row.raised_at))
        elif row.active:
            if row.good_since is None:
                row.good_since = now
            if now - _aware(row.good_since) >= RECOVERY:
                raised_at = row.raised_at
                row.active = False
                row.cleared_at = now
                row.good_since = None
                transitions.append(Transition(obs, "cleared", raised_at))

    for key, row in rows.items():
        if key in seen:
            continue
        # Nobody watches this any more: the check was switched off, the recorder was
        # demoted or deleted, the backup directory unmounted.  Retire it without a
        # delivery — nothing recovered, somebody changed what is watched.
        if row.active:
            activity.record(
                session,
                source="system",
                level="info",
                kind=ACTIVITY_KIND,
                message=f"health: {key} is no longer watched; its alert is withdrawn",
                meta={"key": key, "check": row.check, "state": "retired"},
            )
        session.delete(row)

    for transition in transitions:
        obs = transition.observation
        raised = transition.state == "raised"
        activity.record(
            session,
            source="system",
            level=RAISE_LEVEL.get(obs.check, "warn") if raised else "info",
            kind=ACTIVITY_KIND,
            message=f"{transition.title.removeprefix('Keyup: ')}: {transition.message}",
            meta=transition.as_dict(),
        )
        (log.warning if raised else log.info)("health: %s %s — %s", obs.key, transition.state, obs.message)
    # In the same commit as the state, so that a worker that dies here has left a failed
    # delivery for the next pass to send again, and not a condition nobody was told about.
    outgoing = _queue(session, transitions, settings, now=now)
    session.commit()

    outgoing += _queue(session, standing, settings, now=now, unheard_only=True)
    send(session, outgoing, settings, client=client, what="health")
    return transitions


def unheard(
    session: Session, rule: AlertRule, channel: str, subject: str, now: datetime
) -> Notification | None:
    """The newest notification with this subject, when it did **not** get through and is due.

    What the health and disk checks re-send while a level stays bad.  The caller updates the
    row it gets back rather than adding another, and moves its ``created_at`` to the try, so
    an alert relay that is down all night is one line in the delivery log, tried every
    :data:`RESEND_AFTER`.
    """
    newest = session.scalar(
        select(Notification)
        .where(
            Notification.rule_id == rule.id,
            Notification.channel == channel,
            Notification.subject == subject,
        )
        .order_by(Notification.id.desc())
        .limit(1)
    )
    if newest is None or newest.ok or now - _aware(newest.created_at) < RESEND_AFTER:
        return None
    return newest


def _wanted(rule: AlertRule) -> set[str]:
    """The checks a ``health`` rule listens to; empty = all."""
    filters = rule.filters if isinstance(rule.filters, dict) else {}
    raw: list[Any] = []
    if rule.pattern:
        raw += rule.pattern.replace(",", " ").split()
    listed = filters.get("checks")
    if isinstance(listed, list | tuple):
        raw += list(listed)
    elif isinstance(listed, str):
        raw += listed.replace(",", " ").split()
    return {str(item).strip().casefold() for item in raw if str(item).strip()}


class _HealthSummary(CallSummary):
    """A transition wearing the shape :func:`app.alerts.deliver` renders."""

    def __init__(self, transition: Transition, *, url: str, now: datetime) -> None:
        super().__init__(
            call_id=0,
            started_at=now,
            duration_s=0.0,
            system=None,
            talkgroup_id=None,
            talkgroup_tgid=None,
            talkgroup_alias=None,
            talkgroup_ids=[],
            radio_id=None,
            radio_label=None,
            transcript=None,
            quality=None,
            url=url,
            audio_url=url,
        )
        self.transition = transition

    @property
    def title(self) -> str:
        return self.transition.title

    @property
    def message(self) -> str:
        return self.transition.message

    def as_dict(self) -> dict[str, Any]:
        return {**self.transition.as_dict(), "url": self.url}


#: What a notification says until its delivery has been tried.
NOT_SENT = "not sent: the worker stopped before it could be delivered"

#: One delivery to make: the rule, what to say, and the row that records the outcome.
Outgoing = tuple[AlertRule, CallSummary, Notification]


def queue_notification(
    session: Session,
    rule: AlertRule,
    channel: str,
    summary: Any,
    *,
    severity: str,
    now: datetime,
    unheard_only: bool,
) -> Outgoing | None:
    """Put one delivery on record as not sent; the caller commits, then hands it to
    :func:`send`.

    ``unheard_only`` takes the row of a try that failed (:func:`unheard`) instead of adding
    one, and is ``None`` where there is none.
    """
    if unheard_only:
        notification = unheard(session, rule, channel, summary.title, now)
        if notification is None:
            return None
    else:
        notification = Notification(
            rule_id=rule.id, call_id=None, channel=channel, severity=severity, subject=summary.title
        )
        session.add(notification)
    notification.body = summary.message[:4000]
    notification.ok, notification.error = False, NOT_SENT
    notification.created_at = now
    return rule, summary, notification


def send(
    session: Session,
    outgoing: list[Outgoing],
    settings: Settings,
    *,
    client: httpx.Client | None,
    what: str,
) -> None:
    """Make each queued delivery and commit its outcome before the next."""
    session.commit()
    if not outgoing:
        return
    owned = client is None
    http = client or httpx.Client(timeout=settings.alert_timeout_s)
    try:
        for rule, summary, notification in outgoing:
            try:
                deliver(rule, notification.channel, summary, settings, http)
                notification.ok, notification.error = True, None
            except Exception as exc:  # noqa: BLE001 - delivery failures are data
                notification.error = scrub_secrets(f"{type(exc).__name__}: {exc}")[:2000]
                log.warning(
                    "%s: rule %s channel %s failed: %s",
                    what,
                    rule.id,
                    notification.channel,
                    notification.error,
                )
            session.commit()
    finally:
        if owned:
            http.close()


def _queue(
    session: Session,
    transitions: list[Transition],
    settings: Settings,
    *,
    now: datetime,
    unheard_only: bool = False,
) -> list[Outgoing]:
    """Queue each transition on every ``health`` rule that wants it.

    ``unheard_only`` queues it again where the last try failed, and nowhere else.
    """
    if not transitions:
        return []
    rules = list(
        session.scalars(
            select(AlertRule)
            .where(AlertRule.enabled.is_(True), AlertRule.kind == ALERT_KIND)
            .order_by(AlertRule.id)
        )
    )
    base = settings.public_base_url.rstrip("/")
    outgoing: list[Outgoing] = []
    for transition in transitions:
        summary = _HealthSummary(transition, url=f"{base}/admin", now=now)
        check_name = transition.observation.check
        severity = RAISE_LEVEL.get(check_name, "warn") if transition.state == "raised" else "info"
        for rule in rules:
            wanted = _wanted(rule)
            if wanted and check_name not in wanted:
                continue
            for channel in rule.channels or ():
                item = queue_notification(
                    session, rule, channel, summary, severity=severity, now=now, unheard_only=unheard_only
                )
                if item is not None:
                    outgoing.append(item)
            if not unheard_only:
                rule.last_fired_at = now
    return outgoing


# --------------------------------------------------------------------------------------
# GET /api/status
# --------------------------------------------------------------------------------------


def active(session: Session) -> list[HealthCondition]:
    """The conditions raised right now, oldest first."""
    return list(
        session.scalars(
            select(HealthCondition)
            .where(HealthCondition.active.is_(True))
            .order_by(HealthCondition.raised_at)
        )
    )
