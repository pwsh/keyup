"""Derive ``radio_sightings`` from what the archive heard: calls and control-channel events (P5).

Two writers, one partition, so nothing is ever folded twice:

* **the worker pass** (:func:`run_pass`, every 15 minutes, ``app.worker``) walks rows *inserted*
  since its watermark — ``calls.id`` and ``radio_events.id``, which are assigned in arrival
  order — so a backlog uploaded today with last month's timestamps is still picked up, which
  a watermark on ``started_at`` would miss.  The first pass on a deployment does not fold
  history at all: it records the current highest ids as the **origin** and starts from there.
* **the backfill** (:func:`backfill`, ``keyup radios backfill-sightings``) folds history:
  rows at or below the origin, in ``started_at`` / ``at`` windows along
  ``ix_calls_started_at`` / ``ix_radio_events_at``.  The windows it has finished are recorded,
  so running it again over the same dates folds nothing; ``rebuild`` starts both over.

Both read ``calls`` / ``radio_events`` only and write ``radio_sightings`` (through
:func:`app.services.sightings.upsert_sighting`, one statement per radio and site in a
window) and their own two ``settings`` rows.  A call or event with no site, or no resolved
radio, says nothing about *where* a radio was and is skipped.  Every call row counts,
duplicates included: a copy of the same transmission from another site's recorder is a
hearing at that site.

Retention of the derived rows is :func:`purge_heard`, called from the nightly pass with
``radio_sightings_keep_days``; ``import`` rows are an outside list's report and are only
removed by reverting their batch.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.dialects.postgresql import aggregate_order_by, array_agg
from sqlalchemy.orm import Session

from app.models import Call, RadioEvent, RadioSighting, Setting, Talkgroup
from app.services.sightings import upsert_sighting

log = logging.getLogger("app.services.sighting_fold")

__all__ = [
    "BACKFILL_KEY",
    "WATERMARK_KEY",
    "BackfillReport",
    "FoldReport",
    "backfill",
    "purge_heard",
    "rebuild",
    "run_pass",
    "watermark",
]

#: the ``settings`` row holding ``{"call": {"origin", "last"}, "event": {…}}`` (row ids)
WATERMARK_KEY = "radio_sightings_watermark"
#: the ``settings`` row holding the ``[since, until)`` windows the backfill has finished
BACKFILL_KEY = "radio_sightings_backfill"
#: A row is folded only once it has been in the table this long.  Ingest commits one call
#: per short transaction, but ids are handed out at INSERT and become visible at COMMIT, so
#: a row with a lower id can appear just after a higher one; waiting a couple of minutes
#: past the highest id taken keeps the watermark from stepping over it.
SETTLE = timedelta(minutes=2)
#: The most rows of either table one worker pass takes.  A pass after a long outage, or
#: during a backlog upload, catches up over several passes instead of one long transaction.
PASS_ROWS = 200_000


@dataclass
class FoldReport:
    """What one worker pass did."""

    calls: int = 0
    events: int = 0
    sightings: int = 0
    watermark: dict[str, dict[str, int]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "events": self.events,
            "sightings": self.sightings,
            "watermark": self.watermark,
        }


@dataclass
class BackfillReport:
    """What a backfill did (or, with ``dry_run``, would have done)."""

    dry_run: bool = False
    windows: int = 0
    skipped_windows: int = 0
    calls: int = 0
    events: int = 0
    sightings: int = 0
    origin: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "windows": self.windows,
            "skipped_windows": self.skipped_windows,
            "calls": self.calls,
            "events": self.events,
            "sightings": self.sightings,
            "origin": self.origin,
        }


# ---- the two sources, grouped per (radio, site) ------------------------------------------

#: per source: the table's id column and the column the settle delay is measured on
_TABLES: dict[str, tuple[Any, Any]] = {
    "call": (Call.id, Call.ingested_at),
    "event": (RadioEvent.id, RadioEvent.created_at),
}


def _newest(value: Any, at: Any) -> Any:
    """The newest non-null ``value`` in the group: ``(array_agg(v ORDER BY v IS NULL, at DESC))[1]``."""
    return array_agg(aggregate_order_by(value, value.is_(None), at.desc()))[1]


def _call_groups(where: Iterable[ColumnElement[bool]]) -> Any:
    """``(radio_pk, site_id, rows, first, last, tgid)`` per radio and site over ``calls``.

    ``tgid`` is the talkgroup of the newest call in the group that had one (a unit call is
    on none).  ``calls`` carries the talkgroup's row id; the number is on ``talkgroups``.
    """
    return (
        select(
            Call.radio_id,
            Call.site_id,
            func.count(),
            func.min(Call.started_at),
            func.max(Call.started_at),
            _newest(Talkgroup.tgid, Call.started_at),
        )
        .select_from(Call)
        .outerjoin(Talkgroup, Talkgroup.id == Call.talkgroup_id)
        .where(Call.radio_id.is_not(None), Call.site_id.is_not(None), *where)
        .group_by(Call.radio_id, Call.site_id)
    )


def _event_groups(where: Iterable[ColumnElement[bool]]) -> Any:
    """The same shape over ``radio_events``; the talkgroup number is on the row itself."""
    return (
        select(
            RadioEvent.radio_pk,
            RadioEvent.site_id,
            func.count(),
            func.min(RadioEvent.at),
            func.max(RadioEvent.at),
            _newest(RadioEvent.talkgroup_tgid, RadioEvent.at),
        )
        .where(RadioEvent.radio_pk.is_not(None), RadioEvent.site_id.is_not(None), *where)
        .group_by(RadioEvent.radio_pk, RadioEvent.site_id)
    )


#: per source: the grouped query, and the column a backfill window is cut on
_GROUPS: dict[str, tuple[Callable[[Iterable[ColumnElement[bool]]], Any], Any]] = {
    "call": (_call_groups, Call.started_at),
    "event": (_event_groups, RadioEvent.at),
}
#: the heard sources, in the order a pass folds them (:data:`app.services.sightings.HEARD_SOURCES`)
SOURCES = ("call", "event")


def _fold(session: Session, source: str, stmt: Any, *, write: bool = True) -> tuple[int, int]:
    """Fold one grouped query into rolling rows; ``(rows read, sightings written)``."""
    rows = written = 0
    # In (radio, site) order, so two writers folding overlapping radios take the rolling
    # rows' locks in the same order.
    groups = sorted(session.execute(stmt).all(), key=lambda g: (int(g[0]), int(g[1])))
    for radio_pk, site_id, count, first, last, tgid in groups:
        rows += int(count)
        written += 1
        if write:
            upsert_sighting(
                session,
                int(radio_pk),
                source=source,
                at=last,
                first_at=first,
                site_id=int(site_id),
                tgid=tgid,
                count=int(count),
            )
    return rows, written


# ---- state: the watermark, the finished backfill windows, one lock ----------------------

#: ``pg_advisory_xact_lock`` key every writer here takes first: the worker pass, each
#: backfill window and a rebuild serialize on it, so two of them can never fold one row.
_LOCK_KEY = 0x5167_4854  # "QgHT"; any constant no other module uses


def _lock(session: Session) -> None:
    session.execute(select(func.pg_advisory_xact_lock(_LOCK_KEY)))


def _load(session: Session, key: str) -> dict[str, Any]:
    row = session.get(Setting, key)
    return dict(row.value) if row is not None and isinstance(row.value, dict) else {}


def _save(session: Session, key: str, value: dict[str, Any], description: str) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value, description=description))
    else:
        row.value = value  # a new object, so the JSONB column is seen as changed
    session.flush()


def watermark(session: Session) -> dict[str, dict[str, int]]:
    """The worker's watermark, ``{source: {"origin": id, "last": id}}``, created if missing.

    A source seen for the first time starts at the table's current highest id: the worker
    folds only what arrives from then on, and history up to ``origin`` is the backfill's.
    """
    state = _load(session, WATERMARK_KEY)
    changed = False
    for source in SOURCES:
        entry = state.get(source)
        if not isinstance(entry, dict) or "origin" not in entry or "last" not in entry:
            id_col = _TABLES[source][0]
            top = int(session.scalar(select(func.max(id_col))) or 0)
            state[source] = {"origin": top, "last": top}
            changed = True
    if changed:
        _save(session, WATERMARK_KEY, state, "Radio sightings: rows folded so far (worker watermark)")
    return {source: {k: int(v) for k, v in state[source].items()} for source in SOURCES}


# ---- the worker pass --------------------------------------------------------------------


def run_pass(session: Session, *, now: datetime | None = None, max_rows: int = PASS_ROWS) -> FoldReport:
    """Fold every call and event inserted since the watermark; the caller commits.

    Idempotent: the watermark moves in the same transaction as the rows it folded, so a
    pass that fails folds nothing and the next one starts from the same place, and a pass
    with nothing new writes nothing but the watermark it already had.
    """
    now = now or datetime.now(UTC)
    _lock(session)
    state = watermark(session)
    report = FoldReport()
    for source in SOURCES:
        id_col, stamp_col = _TABLES[source]
        last = state[source]["last"]
        # The next ``max_rows`` settled rows by id, wherever they are: ids are not dense
        # (``radio_events`` inserts with ON CONFLICT DO NOTHING, which burns sequence
        # values; a rolled-back upload does too), so a window of ``last + max_rows`` ids
        # could hold nothing while rows wait past it, and the pass would never move.
        window = (
            select(id_col.label("id"))
            .where(id_col > last, stamp_col < now - SETTLE)
            .order_by(id_col)
            .limit(max_rows)
            .subquery()
        )
        low, high = session.execute(select(func.min(window.c.id), func.max(window.c.id))).one()
        if high is None:
            continue
        if int(low) - last > max_rows:
            log.info(
                "radio sightings: %s ids %s..%s are unused (a gap of %s); folding from %s",
                source,
                last + 1,
                int(low) - 1,
                int(low) - last - 1,
                int(low),
            )
        grouped, _ = _GROUPS[source]
        rows, written = _fold(session, source, grouped((id_col > last, id_col <= high)))
        if source == "call":
            report.calls += rows
        else:
            report.events += rows
        report.sightings += written
        state[source]["last"] = int(high)
    _save(
        session,
        WATERMARK_KEY,
        {k: dict(v) for k, v in state.items()},
        "Radio sightings: rows folded so far (worker watermark)",
    )
    report.watermark = state
    return report


# ---- the backfill -----------------------------------------------------------------------

Interval = tuple[datetime, datetime]


def _as_datetime(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.combine(value, time.min, tzinfo=UTC)


def _merge(intervals: Iterable[Interval]) -> list[Interval]:
    out: list[Interval] = []
    for start, end in sorted(intervals):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _subtract(window: Interval, covered: Iterable[Interval]) -> list[Interval]:
    """The parts of ``window`` no interval in ``covered`` contains."""
    todo = [window]
    for c_start, c_end in covered:
        nxt: list[Interval] = []
        for start, end in todo:
            if c_end <= start or c_start >= end:
                nxt.append((start, end))
                continue
            if start < c_start:
                nxt.append((start, c_start))
            if c_end < end:
                nxt.append((c_end, end))
        todo = nxt
    return todo


def _covered(session: Session) -> dict[str, list[Interval]]:
    raw = _load(session, BACKFILL_KEY)
    out: dict[str, list[Interval]] = {}
    for source in SOURCES:
        out[source] = _merge(
            (datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in raw.get(source, [])
        )
    return out


def _save_covered(session: Session, covered: dict[str, list[Interval]]) -> None:
    value = {source: [[a.isoformat(), b.isoformat()] for a, b in spans] for source, spans in covered.items()}
    _save(session, BACKFILL_KEY, value, "Radio sightings: history windows the backfill has folded")


def rebuild(session: Session) -> None:
    """Forget every heard sighting and both state rows, and start the watermark again.

    ``import`` rows are untouched.  Afterwards the worker folds from the tables' current
    highest ids and a backfill over the whole history rebuilds everything before them.
    """
    _lock(session)
    session.execute(delete(RadioSighting).where(RadioSighting.source.in_(SOURCES)))
    session.execute(delete(Setting).where(Setting.key.in_((WATERMARK_KEY, BACKFILL_KEY))))
    session.flush()
    watermark(session)
    session.commit()


def backfill(
    session: Session,
    *,
    since: date | datetime,
    until: date | datetime,
    step_days: int = 7,
    sources: Iterable[str] = SOURCES,
    dry_run: bool = False,
    progress: Callable[[str], None] | None = None,
) -> BackfillReport:
    """Fold history in ``[since, until)`` one ``step_days`` window at a time.

    Read-only on ``calls`` and ``radio_events``.  Each window is one committed transaction
    and reads one ``started_at`` (``at``) range bounded by ``id <= origin`` — the rows the
    worker will never fold — so an interrupted run keeps the windows it finished and a
    rerun skips them.  ``dry_run`` reads and counts and writes nothing, not even the origin.
    """
    if step_days < 1:
        raise ValueError("step_days must be at least 1")
    wanted = [source for source in SOURCES if source in set(sources)]
    start, stop = _as_datetime(since), _as_datetime(until)
    if stop <= start:
        raise ValueError("until must be after since")
    report = BackfillReport(dry_run=dry_run)
    state = watermark(session)
    if dry_run:
        session.rollback()  # a dry run leaves no trace, not even the origin
    else:
        session.commit()
    report.origin = {source: state[source]["origin"] for source in SOURCES}
    step = timedelta(days=step_days)

    cursor = start
    while cursor < stop:
        end = min(cursor + step, stop)
        if not dry_run:
            _lock(session)
        covered = _covered(session)
        did_any = False
        for source in wanted:
            todo = _subtract((cursor, end), covered[source])
            if not todo:
                continue
            did_any = True
            grouped, stamp = _GROUPS[source]
            id_col = _TABLES[source][0]
            for a, b in todo:
                rows, written = _fold(
                    session,
                    source,
                    grouped((stamp >= a, stamp < b, id_col <= report.origin[source])),
                    write=not dry_run,
                )
                if source == "call":
                    report.calls += rows
                else:
                    report.events += rows
                report.sightings += written
            covered[source] = _merge([*covered[source], (cursor, end)])
        report.windows += 1
        if not did_any:
            report.skipped_windows += 1
        if dry_run:
            session.rollback()
        else:
            _save_covered(session, covered)
            session.commit()
        if progress is not None:
            progress(
                f"{cursor.date()} .. {end.date()}: "
                + (
                    "already folded"
                    if not did_any
                    else f"{report.calls} calls, {report.events} events so far"
                )
            )
        cursor = end
    return report


# ---- retention --------------------------------------------------------------------------


def purge_heard(session: Session, *, keep_days: int, now: datetime, dry_run: bool = False) -> int:
    """Delete ``call`` / ``event`` sightings last seen more than ``keep_days`` ago.

    ``import`` rows are never touched here: they are an outside list's report and leave
    with their batch.  ``keep_days <= 0`` keeps everything.  The table is bounded by radios
    x sites, so one DELETE is enough.
    """
    if keep_days <= 0:
        return 0
    cutoff = now - timedelta(days=keep_days)
    doomed = (RadioSighting.source.in_(SOURCES), RadioSighting.last_at < cutoff)
    if dry_run:
        return int(session.scalar(select(func.count()).select_from(RadioSighting).where(*doomed)) or 0)
    removed = int(session.execute(delete(RadioSighting).where(*doomed)).rowcount or 0)
    session.commit()
    if removed:
        log.info("retention: purged %s radio sightings last heard over %s days ago", removed, keep_days)
    return removed
