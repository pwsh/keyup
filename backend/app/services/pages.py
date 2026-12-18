"""Tone pages: storing who was paged, linking twins, test pages and suggestions (docs/TONE_PAGES.md).

The matcher itself is pure (:mod:`app.audioproc.pages`); this module is everything around
it that needs the database:

:func:`record_pages`
    run by the audio pass right after tone detection, in the same transaction, and by
    ``keyup pages rematch``.  Replaces the call's ``call_pages`` rows with what the plan
    says now, marks them a test when the call falls in a pager-test window (or its
    transcript already says so), and links them to a *twin* — the same page heard on
    another channel — by giving both the same ``event_id``.
:func:`mark_test_from_transcript`
    run by the transcription worker: a transcript that matches ``page_test_pattern`` marks
    the call's page event a test.  An alert already sent stays sent.
:func:`rematch`
    the archive pass behind ``keyup pages rematch`` and ``POST /api/admin/tone-plan/rematch``:
    reads ``audio_meta.tones`` back, never the audio.
:func:`suggest`
    the pairs nobody has named yet, with the unit the dispatcher said after them.

**Twins are order-independent.**  Whichever copy is stored second finds the first inside
``page_twin_window_s`` and adopts its ``event_id``; the first never needs updating.  The
delete, the lookup and the insert run under one transaction-scoped advisory lock
(:data:`PAGE_LINK_LOCK_CLASS`) so two audio workers storing the two copies at the same
moment cannot both miss each other; the transcript's test mark takes the same lock.  Only
``call_pages`` is written under it, and the inserts take ``FOR KEY SHARE`` on ``calls``,
which the audio pass's ``FOR NO KEY UPDATE`` does not block — so it cannot deadlock against
the call-row lock order (§5.2).  A call with no tone takes no lock: it can only lose rows.

**A reconcile swap keeps the event.**  When a second recorder's copy of the same
transmission takes the primary row (:func:`app.ingest.reconcile._swap`), the copy it
displaced already stored — and announced — the page.  The winner's own audio pass then
inherits that event from its duplicates rather than starting a new one, and announces
only entries the event did not already carry, so one transmission is one alert.
"""

from __future__ import annotations

import logging
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import regex
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.audioproc.pages import DEFAULT_TOLERANCE_HZ, PageMatch, PlanEntry, match_pages
from app.config import Settings
from app.models import Call, CallPage, System, Talkgroup, TonePlanEntry

log = logging.getLogger("app.services.pages")

__all__ = [
    "PAGE_EVENT_MAX_AGE",
    "PAGE_LINK_LOCK_CLASS",
    "PAGE_REMATCH_LOCK_CLASS",
    "PAGE_RETRIED_MAX_AGE",
    "PageRecord",
    "RematchBusy",
    "Suggestion",
    "applicable_entries",
    "cluster_pairs",
    "enabled_entries",
    "extract_unit_name",
    "in_test_window",
    "mark_test_from_transcript",
    "parse_test_windows",
    "plan_entry",
    "record_pages",
    "rematch",
    "should_announce",
    "suggest",
    "test_pattern_matches",
    "twins_of",
]

#: ``pg_advisory_xact_lock(4247, 0)`` — the twin lookup and the insert that follows it.
#: 4242-4246 are taken (conversations, dedupe, reconcile, unit reconcile, metadata paths).
PAGE_LINK_LOCK_CLASS = 4247
#: ``pg_try_advisory_lock(4248, 0)``, held on a connection of its own for the whole of a
#: rematch: at most one archive pass at a time, and a second one is refused, not queued.
PAGE_REMATCH_LOCK_CLASS = 4248
#: A page stored for a call older than this is not announced on the bus (``call.paged``):
#: it is an archive pass — a reprocess, a backlog import — and paging somebody's phone for a
#: dispatch from last month helps nobody.  Live calls are processed within seconds.
PAGE_EVENT_MAX_AGE = timedelta(minutes=30)
#: …and the limit for a call whose audio job had already been claimed once and did not
#: finish: the worker was stopped or died with the page in flight, or the pass failed and was
#: retried.  That call was live when its pass began; the delay is ours.  Covers one round of
#: the stale audio reaper: 30 minutes (``app.audioproc.jobs.STALE_MINUTES``) and its
#: five-minute tick.
PAGE_RETRIED_MAX_AGE = timedelta(minutes=45)
#: Wall clock one test-pattern match may take (the same budget alert regexes get).
_REGEX_TIMEOUT_S = 0.1
_DAYS = {"sun": 6, "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5}
_WINDOW_RE = re.compile(
    r"^\s*(?P<day>[a-z]{3})[a-z]*\s+(?P<start>\d{1,2}:\d{2})\s*-\s*(?P<end>\d{1,2}:\d{2})\s*$",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------------------
# the plan
# --------------------------------------------------------------------------------------


def plan_entry(row: TonePlanEntry) -> PlanEntry:
    """The matcher's view of one stored entry."""
    return PlanEntry(
        id=row.id,
        label=row.label,
        kind=row.kind,
        a_hz=float(row.a_hz),
        b_hz=float(row.b_hz) if row.b_hz is not None else None,
        tolerance_hz=float(row.tolerance_hz or DEFAULT_TOLERANCE_HZ),
        role=row.role,
    )


def enabled_entries(session: Session) -> list[TonePlanEntry]:
    """Every enabled entry, in id order.  The table is small; it is read whole."""
    return list(
        session.scalars(
            select(TonePlanEntry).where(TonePlanEntry.enabled.is_(True)).order_by(TonePlanEntry.id)
        )
    )


def applicable_entries(
    entries: Iterable[TonePlanEntry], system_id: int | None, talkgroup_id: int | None
) -> list[PlanEntry]:
    """The entries whose scope covers a call on ``system_id`` / ``talkgroup_id``."""
    return [
        plan_entry(row)
        for row in entries
        if (row.system_id is None or row.system_id == system_id)
        and (row.talkgroup_id is None or row.talkgroup_id == talkgroup_id)
    ]


# --------------------------------------------------------------------------------------
# test pages
# --------------------------------------------------------------------------------------


def parse_test_windows(raw: str | None) -> list[tuple[int, time, time]]:
    """``"sun 09:50-10:20, wed 19:00-19:15"`` → ``[(weekday, start, end), …]`` (Monday = 0).

    An end earlier than the start crosses midnight: ``sat 23:50-00:10`` runs into Sunday.

    An item that does not parse is logged and skipped rather than failing the call it is
    being applied to.
    """
    out: list[tuple[int, time, time]] = []
    for item in (raw or "").split(","):
        if not item.strip():
            continue
        found = _WINDOW_RE.match(item)
        day = _DAYS.get(found.group("day").lower()) if found else None
        try:
            if found is None or day is None:
                raise ValueError(item)
            start = time.fromisoformat(found.group("start").zfill(5))
            end = time.fromisoformat(found.group("end").zfill(5))
        except ValueError:
            log.warning("pages: ignoring pager-test window %r (expected e.g. 'sun 09:50-10:20')", item)
            continue
        out.append((day, start, end))
    return out


def in_test_window(when: datetime, windows: Sequence[tuple[int, time, time]], tz: str) -> bool:
    """Is ``when`` inside one of the windows, read in the deployment's local time?"""
    if not windows:
        return False
    try:
        zone = ZoneInfo(tz or "UTC")
    except (KeyError, ValueError):  # pragma: no cover - TZ is validated at start-up
        zone = ZoneInfo("UTC")
    local = (when if when.tzinfo else when.replace(tzinfo=UTC)).astimezone(zone)
    moment = local.time().replace(tzinfo=None)
    weekday = local.weekday()
    for day, start, end in windows:
        if start <= end:
            if day == weekday and start <= moment <= end:
                return True
        # ``sat 23:50-00:10``: the window starts on its day and ends on the next one.
        elif (day == weekday and moment >= start) or ((day + 1) % 7 == weekday and moment <= end):
            return True
    return False


def test_pattern_matches(text: str | None, pattern: str | None) -> bool:
    """Does the transcript say this was a test?  A bad or slow pattern says no."""
    if not text or not pattern or not pattern.strip():
        return False
    try:
        return regex.search(pattern, text, regex.IGNORECASE, timeout=_REGEX_TIMEOUT_S) is not None
    except (regex.error, TimeoutError) as exc:
        log.warning("pages: page_test_pattern %r is unusable: %s", pattern, exc)
        return False


def mark_test_from_transcript(
    session: Session, call_id: int, text: str | None, settings: Settings
) -> int:
    """Mark the call's page event a test when its transcript says so; returns rows changed.

    Costs nothing for a transcript that does not match — the pattern is tested before any
    query.  The whole *event* is marked, so the twin heard on the other channel (whose own
    transcript may be the half that did not catch the words) is labelled too.
    """
    if not test_pattern_matches(text, getattr(settings, "page_test_pattern", "")):
        return 0
    # Under the linking lock, so a twin being stored this moment either sees the mark (and
    # copies it) or is stored first and is marked here with the rest of its event.
    _link_lock(session)
    events = select(CallPage.event_id).where(CallPage.call_id == call_id).scalar_subquery()
    result = session.execute(
        update(CallPage)
        .where(CallPage.event_id.in_(events), CallPage.is_test.is_(False))
        .values(is_test=True)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


# --------------------------------------------------------------------------------------
# storing a call's pages
# --------------------------------------------------------------------------------------


@dataclass
class PageRecord:
    """What :func:`record_pages` did for one call."""

    rows: list[CallPage] = field(default_factory=list)
    #: the call had page rows before this pass replaced them
    replaced: int = 0
    #: the event the rows joined — another call's id when a twin was found
    event_id: int | None = None
    twin_call_id: int | None = None
    #: the event was inherited from another copy of this call (a reconcile swap): these
    #: are the entries that event already carried, and was announced for
    inherited_entries: set[int] | None = None

    @property
    def matched(self) -> list[CallPage]:
        return [row for row in self.rows if row.entry_id is not None]

    @property
    def new_entries(self) -> set[int]:
        """Matched entries this call adds to its event — all of them unless inherited."""
        mine = {row.entry_id for row in self.matched if row.entry_id is not None}
        return mine - (self.inherited_entries or set())


def _link_lock(session: Session) -> None:
    session.execute(select(func.pg_advisory_xact_lock(PAGE_LINK_LOCK_CLASS, 0)))


def _inherited(session: Session, call: Call) -> tuple[int, set[int], bool] | None:
    """``(event_id, entry ids, is_test)`` of the pages this call's other copies stored, if any.

    A copy is another recorder's recording of the same transmission.  After a reconcile swap
    it is the duplicate that was primary and already announced the page; for a call demoted
    while its own audio pass ran, it is the primary.
    """
    primary = call.duplicate_of or call.id
    rows = session.execute(
        select(CallPage.event_id, CallPage.entry_id, CallPage.is_test)
        .join(Call, Call.id == CallPage.call_id)
        .where(or_(Call.id == primary, Call.duplicate_of == primary), Call.id != call.id)
        .order_by(CallPage.event_id)
    ).all()
    if not rows:
        return None
    return (
        int(rows[0].event_id),
        {int(r.entry_id) for r in rows if r.entry_id is not None},
        any(r.is_test for r in rows),
    )


def _page_at(call: Call, start_s: float) -> datetime:
    return call.started_at + timedelta(seconds=float(start_s))


def _same_tones(mine: CallPage | PageMatch, theirs: CallPage, tolerance: float) -> bool:
    if mine.kind != theirs.kind:
        return False
    if abs(mine.a_hz - theirs.a_hz) > tolerance:
        return False
    if (mine.b_hz is None) != (theirs.b_hz is None):
        return False
    return mine.b_hz is None or abs(mine.b_hz - (theirs.b_hz or 0.0)) <= tolerance


def _find_twin(
    session: Session, call: Call, matches: Sequence[PageMatch], window_s: float
) -> tuple[int, int] | None:
    """``(event_id, call_id)`` of the closest twin page on another channel, or ``None``.

    A twin is a page on a different talkgroup or system, starting within ``window_s`` of
    one of ours, that either matched an entry we matched or — when one side matched
    nothing — carries the same tones within :data:`DEFAULT_TOLERANCE_HZ`.
    """
    if not matches or window_s <= 0:
        return None
    window = timedelta(seconds=window_s)
    times = [_page_at(call, m.start_s) for m in matches]
    candidates = session.execute(
        select(CallPage)
        .join(Call, Call.id == CallPage.call_id)
        .where(
            CallPage.page_at >= min(times) - window,
            CallPage.page_at <= max(times) + window,
            CallPage.call_id != call.id,
            Call.duplicate_of.is_(None),
            (CallPage.system_id != call.system_id)
            | CallPage.talkgroup_id.is_distinct_from(call.talkgroup_id),
        )
    ).scalars().all()
    if not candidates:
        return None
    by_call: dict[int, list[CallPage]] = defaultdict(list)
    for row in candidates:
        by_call[row.call_id].append(row)
    mine_entries = {m.entry.id for m in matches if m.entry is not None}
    best: tuple[float, int, int] | None = None
    for other_id, rows in by_call.items():
        theirs_entries = {r.entry_id for r in rows if r.entry_id is not None}
        shared = mine_entries & theirs_entries
        either_blank = not mine_entries or not theirs_entries
        for match, at in zip(matches, times, strict=True):
            for row in rows:
                gap = abs((row.page_at - at).total_seconds())
                if gap > window_s:
                    continue
                if shared:
                    ok = match.entry is not None and match.entry.id == row.entry_id
                else:
                    ok = either_blank and _same_tones(match, row, DEFAULT_TOLERANCE_HZ)
                if ok and (best is None or (gap, other_id) < (best[0], best[2])):
                    best = (gap, row.event_id, other_id)
    return (best[1], best[2]) if best is not None else None


def record_pages(
    session: Session,
    call: Call,
    settings: Settings,
    *,
    entries: Sequence[TonePlanEntry] | None = None,
) -> PageRecord:
    """Replace the call's ``call_pages`` rows with what the tone plan says about its tones.

    Reads ``call.audio_meta`` (``tones`` and ``tone_pattern``) and nothing else, so it
    serves the live audio pass and the archive rematch alike.  The rows are added to the
    session, not committed: the caller owns the transaction.  ``entries`` lets a batch
    pass read the plan once; by default the enabled entries are read here.
    """
    record = PageRecord()
    meta = call.audio_meta if isinstance(call.audio_meta, dict) else {}
    toned = bool(call.tone_detected and meta.get("tones"))
    if toned:
        _link_lock(session)
    record.replaced = int(
        session.execute(
            delete(CallPage)
            .where(CallPage.call_id == call.id)
            .execution_options(synchronize_session=False)
        ).rowcount
        or 0
    )
    if not toned:
        return record
    plan = enabled_entries(session) if entries is None else entries
    matches = match_pages(
        meta.get("tones"),
        meta.get("tone_pattern"),
        applicable_entries(plan, call.system_id, call.talkgroup_id),
    )
    if not matches:
        return record

    first_at = _page_at(call, matches[0].start_s)
    is_test = in_test_window(
        first_at, parse_test_windows(getattr(settings, "page_test_windows", "")), settings.tz
    ) or test_pattern_matches(call.transcript_text, getattr(settings, "page_test_pattern", ""))

    inherited = _inherited(session, call)
    twin = None
    if inherited is not None:
        record.event_id, record.inherited_entries, inherited_test = inherited
        is_test = is_test or inherited_test
    else:
        twin = _find_twin(
            session, call, matches, float(getattr(settings, "page_twin_window_s", 5.0) or 0.0)
        )
        record.event_id, record.twin_call_id = twin if twin is not None else (call.id, None)
    if twin is not None and not is_test:
        # A twin already marked a test (its transcript said so) makes this copy one too.
        is_test = bool(
            session.scalar(
                select(func.bool_or(CallPage.is_test)).where(CallPage.event_id == record.event_id)
            )
        )
    for seq, match in enumerate(matches):
        row = CallPage(
            call_id=call.id,
            entry_id=match.entry.id if match.entry is not None else None,
            seq=seq,
            kind=match.kind,
            start_s=round(match.start_s, 3),
            end_s=round(match.end_s, 3),
            a_hz=round(match.a_hz, 1),
            b_hz=round(match.b_hz, 1) if match.b_hz is not None else None,
            page_at=_page_at(call, match.start_s),
            system_id=call.system_id,
            talkgroup_id=call.talkgroup_id,
            event_id=record.event_id,
            is_test=is_test,
        )
        session.add(row)
        record.rows.append(row)
    session.flush()
    return record


def should_announce(
    call: Call, record: PageRecord, *, retried: bool = False, now: datetime | None = None
) -> bool:
    """Is this the moment to raise ``call.paged`` — a live call, paged for the first time?

    Not for a call that already had page rows (a reprocess), not for one the push path
    marked ``backlog``/``bulk``, not for anything older than :data:`PAGE_EVENT_MAX_AGE`
    (:data:`PAGE_RETRIED_MAX_AGE` when this pass is the ``retried`` one of an earlier claim),
    and not for the winner of a reconcile swap unless it names an entry the displaced copy
    did not (that copy already announced the rest).
    """
    from app.ingest.flow import priority_class  # noqa: PLC0415 - imports the models

    if not record.matched or record.replaced or not record.new_entries:
        return False
    if priority_class(call.ingest_priority) in ("backlog", "bulk"):
        return False
    now = now or datetime.now(UTC)
    return now - call.started_at <= (PAGE_RETRIED_MAX_AGE if retried else PAGE_EVENT_MAX_AGE)


def twins_of(session: Session, call_id: int) -> list[dict[str, Any]]:
    """The other calls in this call's page event: where else the same page was heard."""
    events = select(CallPage.event_id).where(CallPage.call_id == call_id).scalar_subquery()
    rows = session.execute(
        select(
            Call.id,
            Call.started_at,
            Call.system_id,
            System.name.label("system_name"),
            Call.talkgroup_id,
            Talkgroup.tgid,
            func.coalesce(Talkgroup.alias, Call.talkgroup_alias_at_record).label("talkgroup_alias"),
        )
        .join(System, System.id == Call.system_id)
        .outerjoin(Talkgroup, Talkgroup.id == Call.talkgroup_id)
        .where(
            Call.id.in_(select(CallPage.call_id).where(CallPage.event_id.in_(events))),
            Call.id != call_id,
        )
        .order_by(Call.started_at, Call.id)
    ).all()
    return [dict(row._mapping) for row in rows]


# --------------------------------------------------------------------------------------
# the archive pass
# --------------------------------------------------------------------------------------


class RematchBusy(RuntimeError):
    """Another rematch is running; this one was refused rather than queued."""


def rematch(  # noqa: PLR0913 - the CLI's options, one each
    session: Session,
    settings: Settings,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    system_ids: Sequence[int] | None = None,
    call_ids: Sequence[int] | None = None,
    batch_size: int = 500,
    progress: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, int]:
    """Re-run the matcher over stored calls from ``audio_meta``.

    Only calls with ``tone_detected`` are visited (a partial index), oldest first, so each
    page event keeps the id of the copy heard first.  Nothing is announced on the bus: an
    archive pass never fires an alert.  ``twins`` in the result counts calls that ended up
    linked to another channel's copy — both halves of a pair, once each.

    Calls are read ``batch_size`` at a time but **committed one by one**, so the linking
    lock a live audio pass also needs is held for one call's worth of work, never a batch.
    One rematch at a time: :data:`PAGE_REMATCH_LOCK_CLASS` is tried, not waited for, on a
    connection of its own, and :class:`RematchBusy` is raised when another pass holds it.
    """
    guard = session.get_bind().connect()
    try:
        if not guard.execute(select(func.pg_try_advisory_lock(PAGE_REMATCH_LOCK_CLASS, 0))).scalar():
            raise RematchBusy("a tone-plan rematch is already running")
        guard.commit()
        try:
            return _rematch(
                session, settings, since=since, until=until, system_ids=system_ids,
                call_ids=call_ids, batch_size=batch_size, progress=progress,
            )  # fmt: skip
        finally:
            guard.execute(select(func.pg_advisory_unlock(PAGE_REMATCH_LOCK_CLASS, 0)))
            guard.commit()
    finally:
        guard.close()


def _rematch(  # noqa: PLR0913
    session: Session,
    settings: Settings,
    *,
    since: datetime | None,
    until: datetime | None,
    system_ids: Sequence[int] | None,
    call_ids: Sequence[int] | None,
    batch_size: int,
    progress: Callable[[dict[str, int]], None] | None,
) -> dict[str, int]:
    # The bare column, not ``IS TRUE``: only ``WHERE tone_detected`` matches the partial
    # index ``ix_calls_tone_detected``, and the other spelling is a sequential scan.
    stmt = select(Call.id).where(Call.tone_detected, Call.duplicate_of.is_(None))
    if since is not None:
        stmt = stmt.where(Call.started_at >= since)
    if until is not None:
        stmt = stmt.where(Call.started_at < until)
    if system_ids:
        stmt = stmt.where(Call.system_id.in_(list(system_ids)))
    if call_ids is not None:
        stmt = stmt.where(Call.id.in_(list(call_ids)))
    ids = list(session.scalars(stmt.order_by(Call.started_at, Call.id)))
    session.rollback()
    plan = enabled_entries(session)
    stats = {"calls": 0, "pages": 0, "matched": 0, "unmatched": 0, "twins": 0, "batches": 0}
    for offset in range(0, len(ids), max(1, batch_size)):
        chunk = ids[offset : offset + batch_size]
        calls = session.scalars(
            select(Call).where(Call.id.in_(chunk)).order_by(Call.started_at, Call.id)
        ).all()
        for call in calls:
            record = record_pages(session, call, settings, entries=plan)
            stats["calls"] += 1
            stats["pages"] += len(record.rows)
            stats["matched"] += len(record.matched)
            stats["unmatched"] += len(record.rows) - len(record.matched)
            stats["twins"] += 1 if record.twin_call_id is not None else 0
            session.commit()
        stats["batches"] += 1
        if progress is not None:
            progress(dict(stats))
    return stats


# --------------------------------------------------------------------------------------
# suggestions
# --------------------------------------------------------------------------------------

#: The words a dispatcher's first named unit ends with.
_UNIT_WORDS = ("fire", "fd", "ambulance", "ems", "rescue", "department")
_UNIT_RE = re.compile(r"\b(?:" + "|".join(_UNIT_WORDS) + r")$", re.IGNORECASE)
#: How many leading phrases may come before the named unit ("Attention, Riverbend Fire, …").
_LEAD_PHRASES = 3
#: The longest name kept: a joint page ("Pine Grove Fire and Oak Hollow Fire") is seven
#: words; anything longer is a sentence that happens to end in "fire".
_MAX_NAME_WORDS = 8
#: Joining words kept lower case inside a name.
_SMALL_WORDS = frozenset({"and", "of", "the", "&"})
#: Bucket width for grouping unnamed pairs before they are clustered.
SUGGEST_BUCKET_HZ = 10.0


def _normalize_name(phrase: str) -> str:
    words = re.sub(r"[^\w\s&'-]", " ", phrase).split()
    out = []
    for index, word in enumerate(words):
        if index and word.lower() in _SMALL_WORDS:
            out.append(word.lower())
        elif word.upper() in {"FD", "EMS"} or (word.isupper() and len(word) <= 4):  # noqa: PLR2004
            out.append(word.upper())
        else:
            out.append(word[:1].upper() + word[1:].lower())
    return " ".join(out)


def extract_unit_name(text: str | None) -> str | None:
    """The first unit the dispatcher named: a leading phrase ending in Fire/FD/EMS/….

    ``"Riverbend Fire, RFD 2, respond to …"`` → ``"Riverbend Fire"``.  Phrases are split at
    commas, periods and the like; the first of the first :data:`_LEAD_PHRASES` that ends in
    one of the unit words wins, case and spacing normalized.  ``None`` when none does.
    """
    if not text:
        return None
    phrases = [p.strip() for p in re.split(r"[,.;:!?]", text) if p.strip()]
    for phrase in phrases[:_LEAD_PHRASES]:
        words = phrase.split()
        if not words or len(words) > _MAX_NAME_WORDS:
            continue
        if _UNIT_RE.search(phrase):
            return _normalize_name(phrase)
    return None


@dataclass
class Suggestion:
    """One unnamed pair seen often enough to be worth naming."""

    a_hz: float
    b_hz: float
    #: page events (twins counted once)
    n: int
    #: how many of those had a transcript that named a unit
    named: int
    label: str | None
    confidence: float
    candidates: list[dict[str, Any]]
    samples: list[dict[str, Any]]


def cluster_pairs(
    pairs: Iterable[tuple[float, float]], *, bucket_hz: float = SUGGEST_BUCKET_HZ
) -> dict[tuple[float, float], tuple[float, float]]:
    """Map every ``(a, b)`` to the centre of its cluster.

    Each pair is first put in a ``bucket_hz`` bucket; then, biggest bucket first, every
    bucket within one bucket of it on both tones is folded in.  A 615 Hz tone that rounds
    to 610 one call and 620 the next is therefore still one department.
    """
    values = list(pairs)
    buckets = Counter(
        (round(a / bucket_hz) * bucket_hz, round(b / bucket_hz) * bucket_hz) for a, b in values
    )
    centre_of: dict[tuple[float, float], tuple[float, float]] = {}
    for key, _count in sorted(buckets.items(), key=lambda item: (-item[1], item[0])):
        if key in centre_of:
            continue
        centre_of[key] = key
        for other in buckets:
            if other in centre_of:
                continue
            if abs(other[0] - key[0]) <= bucket_hz and abs(other[1] - key[1]) <= bucket_hz:
                centre_of[other] = key
    return {
        (a, b): centre_of[(round(a / bucket_hz) * bucket_hz, round(b / bucket_hz) * bucket_hz)]
        for a, b in values
    }


def suggest(
    session: Session,
    *,
    days: int = 30,
    min_count: int = 5,
    now: datetime | None = None,
    sample_count: int = 3,
) -> list[Suggestion]:
    """Unnamed two-tone pairs seen ``min_count`` times in ``days``, with a proposed label.

    A pair some enabled entry now matches (accepted since the rows were written) is left
    out.  Twins are one page: a page event contributes one vote, from the first of its
    calls with a transcript that names anything.  Sorted by ``n``, low confidence kept.
    """
    now = now or datetime.now(UTC)
    rows = session.execute(
        select(
            CallPage.call_id,
            CallPage.event_id,
            CallPage.a_hz,
            CallPage.b_hz,
            CallPage.system_id,
            CallPage.talkgroup_id,
            CallPage.page_at,
            Call.transcript_text,
        )
        .join(Call, Call.id == CallPage.call_id)
        .where(
            CallPage.entry_id.is_(None),
            CallPage.kind == "two_tone",
            CallPage.page_at >= now - timedelta(days=max(1, days)),
            # another recorder's copy of a transmission already counted on its primary
            Call.duplicate_of.is_(None),
        )
        .order_by(CallPage.page_at)
    ).all()
    plan = enabled_entries(session)
    keep = []
    for row in rows:
        entries = applicable_entries(plan, row.system_id, row.talkgroup_id)
        if any(
            e.kind == "two_tone"
            and abs(row.a_hz - e.a_hz) <= e.tolerance_hz
            and abs(row.b_hz - (e.b_hz or 0.0)) <= e.tolerance_hz
            for e in entries
        ):
            continue
        keep.append(row)
    centres = cluster_pairs((row.a_hz, row.b_hz) for row in keep)
    grouped: dict[tuple[float, float], dict[int, list[Any]]] = defaultdict(lambda: defaultdict(list))
    for row in keep:
        grouped[centres[(row.a_hz, row.b_hz)]][row.event_id].append(row)

    out: list[Suggestion] = []
    for events in grouped.values():
        if len(events) < min_count:
            continue
        votes: Counter[str] = Counter()
        samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        a_values: list[float] = []
        b_values: list[float] = []
        for members in events.values():
            a_values.extend(r.a_hz for r in members)
            b_values.extend(r.b_hz for r in members)
            for member in members:
                name = extract_unit_name(member.transcript_text)
                if name is None:
                    continue
                votes[name] += 1
                if len(samples[name]) < sample_count:
                    samples[name].append(
                        {
                            "call_id": member.call_id,
                            "page_at": member.page_at,
                            "text": (member.transcript_text or "")[:200],
                        }
                    )
                break
        named = sum(votes.values())
        label, top = votes.most_common(1)[0] if votes else (None, 0)
        out.append(
            Suggestion(
                a_hz=round(statistics.median(a_values), 1),
                b_hz=round(statistics.median(b_values), 1),
                n=len(events),
                named=named,
                label=label,
                confidence=round(top / named, 3) if named else 0.0,
                candidates=[{"label": k, "count": v} for k, v in votes.most_common(5)],
                samples=samples.get(label, []) if label else [],
            )
        )
    out.sort(key=lambda s: (-s.n, s.a_hz, s.b_hz))
    return out
