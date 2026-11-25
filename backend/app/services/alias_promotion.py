"""Promote the talker alias a radio sends on air to the radio's alias (P2).

trunkd decodes each transmission's talker alias and keyup stores it per call
(``calls.talker_alias``), but until now nothing ever proposed it for ``radios.alias``.  This
module is the two passes that do, run every 15 minutes by the worker
(:meth:`app.worker.Worker.run_alias_promotion`) and over history by
``keyup radios promote-aliases``:

**Pass 1 — fold.**  ``calls`` grouped by ``(radio_id, talker_alias)`` →
``radio_alias_candidates`` rows with ``source='talker'``, ``confidence='full'`` (trunkd only
publishes an alias once the whole 14-octet field is in), the sightings added and the first
and last ``started_at`` widened.  Every value is stored, including the ones
:mod:`app.services.alias_quality` says are not names (digits only, unreadable characters):
the radio's page shows them, nothing promotes them.  A value that is empty once cleaned is
not stored.  A reconciled duplicate (``duplicate_of``) is the same transmission heard twice
and is not counted again.

**Pass 2 — consensus**, for each radio pass 1 touched: over the radio's talker candidates
last seen within ``alias_promote_window_days``, the eligible values (grouped by
:func:`~app.services.alias_quality.normalise`) compete; the top one is promoted when it has
at least ``alias_promote_min_sightings`` sightings **and** at least
``alias_promote_min_share`` of the eligible ones.  Promotion is
:func:`app.services.alias.apply_alias` with ``source='talker'``, ``confidence='full'``, so an
operator's ``manual`` alias is never touched, a lower-ranked one is replaced, a ``head7``
import is extended, and a talker value that is a strict prefix of the current talker alias
is a candidate only.  Below the share nothing is written: consoles and shared positions that
key up under several names land there, and the radio's page shows the conflict.

**Guard.**  A consensus is still not promoted when its value looks cut off
(:func:`looks_cut_off`, or :data:`CUT_OFF_PREFIX` characters that begin a longer value another
radio sends) or is shared: another physical radio (a different ``(system, radio_id)``; one
unit's plain and fully qualified rows are one radio) already carries it as its alias, or sends
it on air at least ``alias_promote_min_sightings`` times in the window.  Such values name a
position or a cut-off prefix, not a unit; the verdicts are ``cut_off`` and ``shared``.

**Which calls each pass counts.**  The worker keeps its high-water mark on ``ingested_at``
(settings row ``alias_promote_watermark``), not ``started_at``: an sdrtrunk backlog uploaded
days after the traffic has an old ``started_at`` and would fall behind a ``started_at`` mark
for ever.  It stops :data:`SETTLE` short of now so an ingest transaction still in flight
when it looks is not skipped, and folds at most :data:`MAX_RUN_SPAN` per run so a worker that
was down for a month catches up in bounded steps.  The first run on a database with no
watermark counts nothing and sets it: history is the backfill's.

The backfill walks ``started_at`` in windows (``ix_calls_started_at``) and counts only calls
ingested at or before the worker's watermark, which it sets first if there is none, so the
two never count one call twice.  Each range it walks is remembered (settings row
``alias_promote_backfill``) and walking an overlapping range again is refused unless forced,
because sightings add up.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import Call, Radio, RadioAliasCandidate, Setting
from app.services import alias as alias_service
from app.services.alias_quality import clean, is_eligible, normalise

log = logging.getLogger("app.services.alias_promotion")

#: The ``settings`` row holding the worker's ``ingested_at`` high-water mark.
WATERMARK_KEY = "alias_promote_watermark"
#: The ``settings`` row listing the ``started_at`` ranges the backfill has walked.
BACKFILL_KEY = "alias_promote_backfill"
#: How far short of now the worker stops, so an ingest transaction that began before the
#: pass and commits after it is still counted by the next one.
SETTLE = timedelta(minutes=5)
#: The most ``ingested_at`` time one worker run folds.
MAX_RUN_SPAN = timedelta(days=1)
#: Radios per consensus query.
RADIO_CHUNK = 500
#: ``pg_advisory_xact_lock`` key serialising the watermark's readers and writers.
LOCK_KEY = 0x6B5550A1  # "kUP" + alias

SOURCE = "talker"
CONFIDENCE = "full"
#: Characters after which a value ending in one of :data:`CUT_OFF_ENDINGS` was cut short.
CUT_OFF_ENDINGS = frozenset("_-./ ")
#: The length of a value that, when it begins a longer on-air value, is a cut-off copy of it.
CUT_OFF_PREFIX = 8


# ---- consensus (pure) ------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """What the consensus rule says about one radio's talker candidates."""

    #: the value to promote, or ``None``
    value: str | None
    #: ``consensus``, or why not: ``no_eligible``, ``tie``, ``too_few``, ``conflicting``,
    #: ``cut_off``, ``shared`` (the guard)
    reason: str
    top: int = 0
    total: int = 0

    @property
    def share(self) -> float:
        return self.top / self.total if self.total else 0.0


def consensus(
    candidates: Iterable[tuple[str, int, datetime | None]],
    *,
    min_sightings: int,
    min_share: float,
) -> Verdict:
    """The on-air consensus over ``(value, sightings, last_seen_at)`` rows (module docstring).

    Values that differ only in case or spacing are one value, spelled as its most-sighted
    (then most recent) form.  Ineligible values neither win nor count against the winner.
    """
    groups: dict[str, list[Any]] = {}
    for value, sightings, last_seen in candidates:
        if not is_eligible(value) or sightings <= 0:
            continue
        key = normalise(value)
        stamp = last_seen or datetime.min.replace(tzinfo=UTC)
        group = groups.setdefault(key, [0, value, -1, stamp])
        group[0] += sightings
        if (sightings, stamp) > (group[2], group[3]):
            group[1], group[2], group[3] = value, sightings, stamp
    if not groups:
        return Verdict(None, "no_eligible")
    ranked = sorted(groups.values(), key=lambda g: g[0], reverse=True)
    total = sum(g[0] for g in ranked)
    top, value = ranked[0][0], ranked[0][1]
    if len(ranked) > 1 and ranked[1][0] == top:
        return Verdict(None, "tie", top, total)
    if top < min_sightings:
        return Verdict(None, "too_few", top, total)
    # ``top / total >= min_share`` without the float edge (4/5 against 0.8).
    if top < min_share * total - 1e-9:
        return Verdict(None, "conflicting", top, total)
    return Verdict(value, "consensus", top, total)


def looks_cut_off(value: str | None) -> bool:
    """Whether ``value`` ends in a separator, as a name cut short mid-word does (``82_SCSO_``)."""
    cleaned = clean(value)
    return bool(cleaned) and cleaned[-1] in CUT_OFF_ENDINGS


def _norm_sql(column: Any) -> Any:
    """:func:`normalise` in SQL (ASCII case-folding)."""
    return func.lower(func.regexp_replace(func.btrim(column), r"\s+", " ", "g"))


def guard(
    session: Session,
    verdicts: dict[int, Verdict],
    radios: dict[int, Radio],
    *,
    since: datetime,
    min_sightings: int,
) -> dict[int, Verdict]:
    """The consensus verdicts the guard lets through; the others become ``cut_off``/``shared``."""
    keys = {pk: normalise(v.value) for pk, v in verdicts.items() if pk in radios}
    wanted = set(keys.values())
    if not wanted:
        return verdicts
    norm = _norm_sql(RadioAliasCandidate.value)
    # 8-character values that begin a longer value some radio sends.
    prefixes = {k for k in wanted if len(k) == CUT_OFF_PREFIX}
    cut_prefixes: set[str] = set()
    if prefixes:
        cut_prefixes = set(
            session.scalars(
                select(func.substr(norm, 1, CUT_OFF_PREFIX))
                .where(
                    RadioAliasCandidate.source == SOURCE,
                    RadioAliasCandidate.last_seen_at >= since,
                    func.length(norm) > CUT_OFF_PREFIX,
                    func.substr(norm, 1, CUT_OFF_PREFIX).in_(prefixes),
                )
                .distinct()
            )
        )
    # Every physical radio that carries or sends each value.
    owners: dict[str, set[tuple[int, int]]] = {}
    sent = session.execute(
        select(norm, Radio.system_id, Radio.radio_id)
        .join(Radio, Radio.id == RadioAliasCandidate.radio_pk)
        .where(
            RadioAliasCandidate.source == SOURCE,
            RadioAliasCandidate.last_seen_at >= since,
            RadioAliasCandidate.sightings >= min_sightings,
            norm.in_(wanted),
        )
    )
    carried = session.execute(
        select(_norm_sql(Radio.alias), Radio.system_id, Radio.radio_id).where(
            Radio.alias.isnot(None), _norm_sql(Radio.alias).in_(wanted)
        )
    )
    for key, system_id, radio_id in [*sent, *carried]:
        owners.setdefault(key, set()).add((system_id, radio_id))
    kept: dict[int, Verdict] = {}
    for pk, verdict in verdicts.items():
        radio, key = radios.get(pk), keys.get(pk)
        if radio is None or key is None:
            kept[pk] = verdict
        elif looks_cut_off(verdict.value) or key in cut_prefixes:
            kept[pk] = Verdict(None, "cut_off", verdict.top, verdict.total)
        elif owners.get(key, set()) - {(radio.system_id, radio.radio_id)}:
            kept[pk] = Verdict(None, "shared", verdict.top, verdict.total)
        else:
            kept[pk] = verdict
    return kept


# ---- the report ------------------------------------------------------------------------


@dataclass
class Report:
    """What one pass (or one backfill) did; ``as_dict`` is the CLI's output and the log line."""

    windows: int = 0
    calls: int = 0
    #: distinct ``(radio, value)`` pairs folded, and those whose value is not a name
    pair_keys: set[tuple[int, str]] = field(default_factory=set)
    ineligible_keys: set[tuple[int, str]] = field(default_factory=set)
    radios: set[int] = field(default_factory=set)
    verdicts: Counter[str] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    since: datetime | None = None
    until: datetime | None = None
    watermark: datetime | None = None
    skipped: str | None = None
    dry_run: bool = False

    @property
    def pairs(self) -> int:
        return len(self.pair_keys)

    @property
    def ineligible_pairs(self) -> int:
        return len(self.ineligible_keys)

    @property
    def promoted(self) -> int:
        return sum(n for key, n in self.outcomes.items() if key.startswith("applied"))

    def as_dict(self) -> dict[str, Any]:
        return {
            "skipped": self.skipped,
            "dry_run": self.dry_run,
            "since": self.since,
            "until": self.until,
            "watermark": self.watermark,
            "windows": self.windows,
            "calls": self.calls,
            "candidate_pairs": self.pairs,
            "ineligible_pairs": self.ineligible_pairs,
            "radios_touched": len(self.radios),
            "verdicts": dict(sorted(self.verdicts.items())),
            "outcomes": dict(sorted(self.outcomes.items())),
            "promoted": self.promoted,
        }


# ---- pass 1: fold ----------------------------------------------------------------------


def _fold(session: Session, conditions: list[Any], report: Report) -> None:
    """Group the calls matching ``conditions`` and add them to the talker candidates."""
    stmt = (
        select(
            Call.radio_id,
            Call.talker_alias,
            func.count(),
            func.min(Call.started_at),
            func.max(Call.started_at),
        )
        .where(
            Call.talker_alias.isnot(None),
            Call.radio_id.isnot(None),
            Call.duplicate_of.is_(None),
            *conditions,
        )
        .group_by(Call.radio_id, Call.talker_alias)
    )
    merged: dict[tuple[int, str], list[Any]] = {}
    for radio_pk, raw, count, first, last in session.execute(stmt):
        report.calls += count
        value = clean(raw)
        if value is None:
            continue
        entry = merged.setdefault((radio_pk, value), [0, first, last])
        entry[0] += count
        entry[1] = min(entry[1], first)
        entry[2] = max(entry[2], last)
    rows = []
    for (radio_pk, value), (count, first, last) in merged.items():
        report.radios.add(radio_pk)
        report.pair_keys.add((radio_pk, value))
        if not is_eligible(value):
            report.ineligible_keys.add((radio_pk, value))
        rows.append(
            alias_service.candidate_row(
                radio_pk,
                value,
                source=SOURCE,
                confidence=CONFIDENCE,
                at=last,
                sightings=count,
                first_at=first,
            )
        )
    # Sorted, so two writers upserting overlapping rows take their locks in one order.
    rows.sort(key=lambda row: (row["radio_pk"], row["value"]))
    alias_service.record_candidates(session, rows)


def fold_ingested(session: Session, after: datetime, through: datetime, report: Report) -> None:
    """Pass 1 over the calls ingested in ``(after, through]`` (``ix_calls_ingested_at``)."""
    _fold(session, [Call.ingested_at > after, Call.ingested_at <= through], report)


def fold_started(session: Session, start: datetime, end: datetime, cutoff: datetime, report: Report) -> None:
    """Pass 1 over the calls started in ``[start, end)`` and ingested by ``cutoff``.

    ``started_at`` is the range ``ix_calls_started_at`` serves; ``ingested_at`` is a filter
    on the rows it finds, and is what keeps a backfill from counting a call the worker
    counted (or will count).
    """
    _fold(
        session,
        [Call.started_at >= start, Call.started_at < end, Call.ingested_at <= cutoff],
        report,
    )


# ---- pass 2: consensus and promotion ---------------------------------------------------


def _chunks(values: Iterable[int], size: int) -> Iterator[list[int]]:
    ordered = sorted(values)
    for start in range(0, len(ordered), size):
        yield ordered[start : start + size]


def promote(
    session: Session,
    radio_pks: Iterable[int],
    settings: Any,
    report: Report,
    *,
    now: datetime | None = None,
    commit: bool = True,
) -> None:
    """Pass 2 for ``radio_pks``: promote each radio's on-air consensus, if it has one.

    With ``commit``, each promotion locks its one radio row (``FOR UPDATE``), re-decides on
    the locked row and commits on its own, so the job never holds more than one radio lock —
    nothing ingest can deadlock against — and an operator's edit that lands between the
    read and the write wins.  Without it (a dry run) nothing is locked or committed.
    """
    now = now or datetime.now(UTC)
    since = now - timedelta(days=max(1, int(settings.alias_promote_window_days)))
    min_sightings = max(1, int(settings.alias_promote_min_sightings))
    min_share = float(settings.alias_promote_min_share)
    for chunk in _chunks(radio_pks, RADIO_CHUNK):
        by_radio: dict[int, list[tuple[str, int, datetime | None]]] = {}
        rows = session.execute(
            select(
                RadioAliasCandidate.radio_pk,
                RadioAliasCandidate.value,
                RadioAliasCandidate.sightings,
                RadioAliasCandidate.last_seen_at,
            ).where(
                RadioAliasCandidate.radio_pk.in_(chunk),
                RadioAliasCandidate.source == SOURCE,
                RadioAliasCandidate.last_seen_at >= since,
            )
        )
        for radio_pk, value, sightings, last_seen in rows:
            by_radio.setdefault(radio_pk, []).append((value, sightings, last_seen))
        verdicts: dict[int, Verdict] = {}
        for radio_pk in chunk:
            verdict = consensus(by_radio.get(radio_pk, ()), min_sightings=min_sightings, min_share=min_share)
            if verdict.value is None:
                report.verdicts[verdict.reason] += 1
            else:
                verdicts[radio_pk] = verdict
        if not verdicts:
            continue
        radios = {
            radio.id: radio for radio in session.scalars(select(Radio).where(Radio.id.in_(list(verdicts))))
        }
        verdicts = guard(session, verdicts, radios, since=since, min_sightings=min_sightings)
        for verdict in verdicts.values():
            report.verdicts[verdict.reason] += 1
        verdicts = {pk: v for pk, v in verdicts.items() if v.value is not None}
        for radio_pk, verdict in verdicts.items():
            radio = radios.get(radio_pk)
            if radio is None:  # deleted since pass 1
                continue
            outcome, reason = alias_service.decide(
                current=radio.alias,
                current_source=radio.alias_source,
                current_confidence=radio.alias_confidence,
                current_at=radio.alias_updated_at,
                value=verdict.value,
                source=SOURCE,
                at=now,
                consensus=True,
            )
            if outcome == "applied" and commit:
                # Re-read under a lock and decide again on what is there now.
                # FOR NO KEY UPDATE: only alias columns change, so the FOR KEY SHARE a
                # call insert takes on its radio does not wait on this row.
                radio = session.get(
                    Radio, radio_pk, with_for_update={"key_share": True}, populate_existing=True
                )
                if radio is None:
                    session.rollback()
                    continue
            if outcome == "applied":
                decision = alias_service.apply_alias(
                    session,
                    radio,
                    verdict.value,
                    source=SOURCE,
                    confidence=CONFIDENCE,
                    at=now,
                    by="alias_promotion",
                    consensus=True,
                    record=False,
                )
                outcome, reason = decision.outcome, decision.reason
                if commit:
                    session.commit()
            report.outcomes[f"{outcome}:{reason}"] += 1


# ---- watermark and backfill bookkeeping ------------------------------------------------


def _lock(session: Session, *, wait: bool) -> bool:
    if wait:
        session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK_KEY})
        return True
    return bool(session.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": LOCK_KEY}).scalar())


def _moment(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:  # a hand-edited row
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def read_watermark(session: Session) -> datetime | None:
    """The worker's ``ingested_at`` high-water mark, or ``None`` before the first run."""
    row = session.get(Setting, WATERMARK_KEY)
    return _moment(row.value) if row is not None else None


def set_watermark(session: Session, when: datetime) -> None:
    row = session.get(Setting, WATERMARK_KEY)
    if row is None:
        row = Setting(key=WATERMARK_KEY, description="On-air alias promotion: ingested_at watermark")
        session.add(row)
    row.value = when.isoformat()


def backfilled_ranges(session: Session) -> list[tuple[datetime, datetime]]:
    """The ``started_at`` ranges earlier backfills walked."""
    row = session.get(Setting, BACKFILL_KEY)
    ranges = []
    for item in row.value if row is not None and isinstance(row.value, list) else []:
        start, end = _moment(item.get("since")), _moment(item.get("until"))
        if start is not None and end is not None:
            ranges.append((start, end))
    return ranges


def _remember_range(session: Session, since: datetime, until: datetime, cutoff: datetime) -> None:
    row = session.get(Setting, BACKFILL_KEY)
    if row is None:
        row = Setting(key=BACKFILL_KEY, description="On-air alias promotion: backfilled ranges", value=[])
        session.add(row)
    entry = {"since": since.isoformat(), "until": until.isoformat(), "cutoff": cutoff.isoformat()}
    # A new list, so the JSONB column is seen as changed.
    row.value = [*(row.value or []), entry]


def overlapping_ranges(session: Session, since: datetime, until: datetime) -> list[tuple[datetime, datetime]]:
    return [(s, u) for s, u in backfilled_ranges(session) if s < until and since < u]


# ---- the two entry points --------------------------------------------------------------


def run_incremental(session: Session, settings: Any, *, now: datetime | None = None) -> Report:
    """One worker pass: fold what was ingested since the watermark, promote the touched radios.

    Commits: pass 1 and the new watermark together, then each promotion on its own.
    """
    report = Report()
    if not settings.alias_promote_enabled:
        report.skipped = "disabled"
        return report
    if not _lock(session, wait=False):
        report.skipped = "busy"
        return report
    now = now or datetime.now(UTC)
    through = now - SETTLE
    after = read_watermark(session)
    if after is None:
        # History is the backfill's (keyup radios promote-aliases); count from here on.
        set_watermark(session, through)
        session.commit()
        report.skipped = "initialised"
        report.watermark = through
        return report
    if after >= through:
        session.rollback()
        report.skipped = "up_to_date"
        report.watermark = after
        return report
    through = min(through, after + MAX_RUN_SPAN)
    report.since, report.until = after, through
    fold_ingested(session, after, through, report)
    set_watermark(session, through)
    report.watermark = through
    session.commit()
    promote(session, report.radios, settings, report, now=now)
    return report


def backfill(
    session: Session,
    settings: Any,
    *,
    since: datetime,
    until: datetime,
    step: timedelta,
    dry_run: bool = False,
    force: bool = False,
    now: datetime | None = None,
    progress: Any = None,
) -> Report:
    """Fold the calls started in ``[since, until)`` window by window, then promote.

    Read-only on ``calls``.  Counts only calls ingested at or before the worker's watermark,
    setting the watermark first when there is none, so the worker picks up exactly where the
    backfill's calls end.  Raises :class:`ValueError` for an overlap with an earlier
    backfill unless ``force``.  A dry run commits nothing and returns the same report.
    """
    if until <= since:
        raise ValueError("--until must be after --since")
    if step <= timedelta(0):
        raise ValueError("--step-days must be positive")
    now = now or datetime.now(UTC)
    report = Report(since=since, until=until, dry_run=dry_run)
    if not dry_run:
        _lock(session, wait=True)
    overlaps = overlapping_ranges(session, since, until)
    if overlaps and not force:
        session.rollback()
        spans = ", ".join(f"{s.isoformat()}..{u.isoformat()}" for s, u in overlaps)
        raise ValueError(
            f"already backfilled {spans}: sightings would be counted twice (--force to do it anyway)"
        )
    cutoff = read_watermark(session)
    if cutoff is None:
        cutoff = now - SETTLE
        if not dry_run:
            set_watermark(session, cutoff)
            session.commit()
    report.watermark = cutoff
    start = since
    while start < until:
        end = min(start + step, until)
        fold_started(session, start, end, cutoff, report)
        report.windows += 1
        if not dry_run:
            session.commit()
        if progress is not None:
            progress(start, end, report)
        start = end
    # A dry run always decides (it commits nothing), so it previews promotion while it is off.
    if settings.alias_promote_enabled or dry_run:
        promote(session, report.radios, settings, report, now=now, commit=not dry_run)
    else:
        report.skipped = "promotion_disabled"
    if dry_run:
        session.rollback()
        return report
    _lock(session, wait=True)
    _remember_range(session, since, until, cutoff)
    # Never moves it back: the worker may have advanced it while the windows were walked.
    current = read_watermark(session)
    if current is None or current < cutoff:
        set_watermark(session, cutoff)
    session.commit()
    return report


__all__ = [
    "BACKFILL_KEY",
    "MAX_RUN_SPAN",
    "SETTLE",
    "WATERMARK_KEY",
    "Report",
    "Verdict",
    "guard",
    "looks_cut_off",
    "backfill",
    "backfilled_ranges",
    "consensus",
    "fold_ingested",
    "fold_started",
    "promote",
    "read_watermark",
    "run_incremental",
    "set_watermark",
]
