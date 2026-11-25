"""Commit a reviewed radio alias list import, and revert one (P3).

A dry run (:func:`app.ingest.radio_alias_import.create_dry_run_batch`) stores the plan's
report and the parsed records on a ``radio_import_batches`` row.  This module applies that
batch and takes it back again.

:func:`commit`
    1. Only a ``dry_run`` batch commits.  When another batch with the same file
       (``sha256``), ``system_map`` and ``options`` is already ``committed``, the commit is
       refused (:class:`DuplicateImport`) unless ``force``.
    2. The stored records are planned again against the archive as it is now.  If the new
       plan differs **materially** from the reviewed report the commit is refused
       (:class:`PlanDrift`) and nothing is written; the operator runs a fresh dry run.
       *Materially* means: any list row whose status (``matched``, ``ambiguous``,
       ``not_heard``, ``rejected``, ``skipped``), the radio rows it names, or the alias
       outcome per radio (``applied``, ``truncation_extension``, ``kept_manual``,
       ``kept_longer``, ``candidate_only``, ``no_change``, ``kept``) is not what the
       reviewed report says — exactly the ``(line_no, status, radio_pk, outcome)`` columns
       of the per-row report.  The current alias text a decision was taken against, and
       the unknown site/talkgroup lists, are not material: what the report said would
       happen is still what happens.  ``force`` never overrides drift.
    3. Each decision is applied through :func:`app.services.alias.apply_alias` (source
       ``import``, confidence ``head7``/``unknown``, ``at`` = the list's date, the batch's
       id), which also keeps every value as a candidate and stamps ``radios.alias_batch_id``
       where it applied.  An outcome that is not the planned one aborts the commit (a
       concurrent write slipped in); the radio rows are locked ``FOR UPDATE`` while the
       batch applies.
    4. Each proposed radio gets an external sighting through
       :func:`app.services.sightings.upsert_sighting` (source ``import``: site, talkgroup,
       WACN, date; the list's NETSYS/NAC/control channel stay in the report only): never
       ``radios.last_seen_at``, ``last_site_id``, ``last_tgid`` or ``call_count``.
    5. ``radio_import_changes`` records, per radio whose alias changed, the old and new
       value of ``alias``, ``alias_source``, ``alias_confidence``, ``alias_updated_at`` and
       ``alias_batch_id``; and, per candidate row and sighting row the batch fed, one
       ``candidate`` / ``sighting`` row whose ``new_value`` is the batch's contribution
       (JSON: how many sightings, first/last date, descriptive fields).

:func:`revert`
    * The alias fields of a radio are restored only while the radio still holds what this
      batch wrote (same ``alias``, ``alias_source`` and ``alias_batch_id``): a later manual
      edit, an on-air promotion or another batch's value is never clobbered.  When the value
      to restore was itself written by a batch that has since been reverted, that batch's
      own old value is restored instead.  When another live batch also reported the value
      this batch wrote (it recorded ``no_change``, so the alias still names this batch), the
      alias stays and is handed to that batch, with change rows under it recording the
      hand-over so that its own revert later restores the older value.
    * Candidate and sighting rows are shared between batches (one rolling row per radio and
      value / site, claimed by the newest batch).  The batch's contribution is subtracted:
      a row nothing else contributed to is deleted; otherwise its count drops, its batch
      claim moves to the newest other committed batch, and its dates and descriptive fields
      are rebuilt from the remaining batches' contributions when they account for the whole
      row.  Another batch's evidence is never deleted.
    * The batch is marked ``reverted``; its change rows stay as the audit record.

:data:`COMMIT_HOOKS` run once after a successful commit; P4's inference
(:func:`app.services.radio_inference.after_import_commit`) is registered there and refreshes
the named radios' suggestions — in the commit's transaction when it is one (``chunk=None``),
else after it in chunks of its own, so no transaction holds more radio rows than one import
chunk (suggestions only: revert leaves them, and the next inference run clears any the
reverted aliases no longer support).
"""

from __future__ import annotations

import copy
import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, distinct, func, or_, select
from sqlalchemy.orm import Session

from app import activity
from app.ingest import radio_alias_import as importer
from app.models import (
    Radio,
    RadioAliasCandidate,
    RadioImportBatch,
    RadioImportChange,
    RadioSighting,
)
from app.services.alias import apply_alias, clean
from app.services.sightings import upsert_sighting

log = logging.getLogger("app.ingest.radio_alias_commit")

__all__ = [
    "ALIAS_FIELDS",
    "CHUNK_RADIOS",
    "COMMITTING",
    "COMMIT_HOOKS",
    "CommitResult",
    "DuplicateImport",
    "ImportStateError",
    "PlanDrift",
    "REVERTING",
    "RevertResult",
    "commit",
    "duplicate_key",
    "find_duplicate",
    "plan_fingerprint",
    "revert",
]

#: the radio columns a batch's alias change is recorded (and reverted) by
ALIAS_FIELDS = ("alias", "alias_source", "alias_confidence", "alias_updated_at", "alias_batch_id")
#: ``radio_import_changes.field`` for a batch's share of a candidate / sighting row
CANDIDATE = "candidate"
SIGHTING = "sighting"
#: a sighting row's fields that follow the newest report.  The list's NETSYS, NAC and control
#: channel are deliberately not among them: they are external corroboration, shown in the
#: report's ``control_channels`` section and never stored (owner decision 2026-11-11).
DESCRIPTIVE = ("tgid", "wacn")
#: how many differing rows a drift refusal lists
DRIFT_EXAMPLES = 20
#: rows per ``IN (…)`` statement when reading other batches' change rows
CHUNK = 5000
#: radios per transaction when a commit or revert runs in chunks (the default).  Each chunk
#: locks its radios, applies or takes back their share and commits, so a radio list of
#: thousands never holds the live feed's radio rows for more than one chunk's time.
CHUNK_RADIOS = 250
#: ``report["progress"]["state"]`` while a chunked commit / revert is under way
COMMITTING = "committing"
REVERTING = "reverting"

#: run once after a commit: ``fn(session, batch, *, commit) -> None``.  ``commit=False``
#: (a single-transaction commit): in that transaction, committing nothing.  ``commit=True``
#: (a chunked commit): after the batch is committed, in transactions the hook commits
#: itself, holding no more radio rows at a time than one import chunk does.
COMMIT_HOOKS: dict[str, Callable[..., None]] = {}

from app.services.radio_inference import after_import_commit as _infer  # noqa: E402 - P4 (T8)

#: P4: re-evaluate the agency / kind / home-system suggestions of the radios the list named
COMMIT_HOOKS["radio_inference"] = _infer


class ImportStateError(Exception):
    """The batch cannot take this step (wrong status, no stored records)."""


class DuplicateImport(Exception):
    """The same list with the same map and options is already committed."""

    def __init__(self, batch_id: int, duplicate_of: int) -> None:
        super().__init__(
            f"batch {batch_id}: the same file, system map and options were already committed "
            f"as batch {duplicate_of}; revert that one first, or force the commit"
        )
        self.duplicate_of = duplicate_of


class PlanDrift(Exception):
    """The archive changed since the dry run: the reviewed report is no longer the plan."""

    def __init__(self, batch_id: int, detail: dict[str, Any]) -> None:
        message = (
            f"batch {batch_id}: the plan has changed since the dry run "
            f"({detail['rows_changed']} report line(s) differ); run a new dry run and review it"
        )
        partial = detail.get("progress")
        if partial and partial.get("radios_done"):
            message += (
                f" — {partial['radios_done']} of {partial['radios_total']} radio(s) were already "
                "committed: revert the batch to take them back (or commit it again to retry the rest)"
            )
        super().__init__(message)
        self.detail = detail


@dataclass
class CommitResult:
    batch_id: int
    radios_changed: int = 0
    alias_decisions: Counter[str] = field(default_factory=Counter)
    candidates: int = 0
    sightings: int = 0
    forced: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "radios_changed": self.radios_changed,
            "alias_decisions": dict(sorted(self.alias_decisions.items())),
            "candidates": self.candidates,
            "sightings": self.sightings,
            "forced": self.forced,
        }

    @classmethod
    def from_dict(cls, batch_id: int, data: dict[str, Any] | None) -> CommitResult:
        data = data or {}
        return cls(
            batch_id,
            radios_changed=int(data.get("radios_changed") or 0),
            alias_decisions=Counter(data.get("alias_decisions") or {}),
            candidates=int(data.get("candidates") or 0),
            sightings=int(data.get("sightings") or 0),
            forced=bool(data.get("forced")),
        )

    def add(self, other: CommitResult) -> None:
        self.radios_changed += other.radios_changed
        self.alias_decisions.update(other.alias_decisions)
        self.candidates += other.candidates
        self.sightings += other.sightings


@dataclass
class RevertResult:
    batch_id: int
    aliases_restored: int = 0
    aliases_kept: int = 0
    #: kept because another live batch still reports the value; claimed by that batch now
    aliases_handed_over: int = 0
    radios_missing: int = 0
    candidates_deleted: int = 0
    candidates_reduced: int = 0
    sightings_deleted: int = 0
    sightings_reduced: int = 0

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, batch_id: int, data: dict[str, Any] | None) -> RevertResult:
        counts = {k: int(v or 0) for k, v in (data or {}).items() if k != "batch_id"}
        return cls(batch_id, **counts)

    def add(self, other: RevertResult) -> None:
        for name, value in other.__dict__.items():
            if name != "batch_id":
                setattr(self, name, getattr(self, name) + value)


# ---------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _alias_state(radio: Radio) -> dict[str, str | None]:
    return {name: _text(getattr(radio, name)) for name in ALIAS_FIELDS}


def _set_alias_state(radio: Radio, state: dict[str, str | None]) -> None:
    radio.alias = state.get("alias")
    radio.alias_source = state.get("alias_source")
    radio.alias_confidence = state.get("alias_confidence")
    radio.alias_updated_at = _when(state.get("alias_updated_at"))
    batch = state.get("alias_batch_id")
    radio.alias_batch_id = int(batch) if batch is not None else None


def _lock(session: Session, batch_id: int) -> RadioImportBatch:
    """The batch row, ``FOR NO KEY UPDATE``: one commit / revert step of a batch at a time,
    while the ``FOR KEY SHARE`` that another batch's revert takes when it hands a shared row's
    claim (``batch_id``) to this batch does not wait on it."""
    batch = session.scalar(
        select(RadioImportBatch)
        .where(RadioImportBatch.id == batch_id)
        .with_for_update(key_share=True)  # FOR NO KEY UPDATE
        .execution_options(populate_existing=True)
    )
    if batch is None:
        raise LookupError(f"no import batch {batch_id}")
    return batch


def _progress(batch: RadioImportBatch) -> dict[str, Any] | None:
    """A chunked commit's / revert's bookkeeping while it is under way (module docstring)."""
    progress = (batch.report or {}).get("progress")
    return copy.deepcopy(progress) if progress else None


def _set_progress(batch: RadioImportBatch, progress: dict[str, Any] | None) -> None:
    report = {k: v for k, v in (batch.report or {}).items() if k != "progress"}
    if progress is not None:
        # A copy: the ORM compares against the loaded value, which must not share a nested
        # dict with what the caller keeps mutating.
        report["progress"] = copy.deepcopy(progress)
    batch.report = report


def _live_batches() -> Any:
    """SQL: the batches whose evidence stands — committed and not being reverted, or part
    way through a chunked commit."""
    state = RadioImportBatch.report["progress"]["state"].astext
    return or_(
        and_(RadioImportBatch.status == "committed", func.coalesce(state, "") != REVERTING),
        and_(RadioImportBatch.status == "dry_run", state == COMMITTING),
    )


def _lock_radios(session: Session, pks: Iterable[int]) -> dict[int, Radio]:
    """Lock a chunk's radio rows ``FOR NO KEY UPDATE`` in ascending ``radio_id`` — the order
    the call and event paths take them in (§5.2b in :mod:`app.db`), so a chunk and an
    upload sharing two units cannot deadlock.  ``FOR NO KEY UPDATE``: only alias columns
    are written, so the ``FOR KEY SHARE`` a call insert takes on its radio does not wait."""
    wanted = sorted(set(pks))
    if not wanted:
        return {}
    return {
        radio.id: radio
        for radio in session.scalars(
            select(Radio)
            .where(Radio.id.in_(wanted))
            .order_by(Radio.radio_id, Radio.id)
            .with_for_update(key_share=True)  # FOR NO KEY UPDATE
            .execution_options(populate_existing=True)
        )
    }


def _widen(span: dict[str, Any], at: datetime | None) -> None:
    span["count"] += 1
    if at is None:
        return
    first, last = _when(span["first"]), _when(span["last"])
    span["first"] = _iso(at if first is None or at < first else first)
    span["last"] = _iso(at if last is None or at > last else last)


def plan_fingerprint(report: dict[str, Any]) -> list[tuple[Any, ...]]:
    """The material columns of a report's per-row table (module docstring, *materially*)."""
    columns = list(report.get("row_columns") or importer.ROW_COLUMNS)
    picks = [columns.index(name) for name in ("line_no", "status", "radio_pk", "outcome")]
    return [tuple(line[i] for i in picks) for line in report.get("row_detail") or []]


def _summary(report: dict[str, Any]) -> dict[str, Any]:
    return {
        "match": report.get("match"),
        "alias": (report.get("alias") or {}).get("by_outcome"),
        "would_change": report.get("would_change"),
    }


def _drift(
    reviewed: dict[str, Any], current: dict[str, Any], *, done_through: int | None = None
) -> dict[str, Any] | None:
    """The differences between two reports' material columns.  ``done_through``: a resumed
    commit's cursor — lines about radios already committed (``radio_pk <= done_through``)
    are left out on both sides, since those radios now hold what the batch wrote."""
    before, after = plan_fingerprint(reviewed), plan_fingerprint(current)
    if done_through is not None:
        before, after = (
            [t for t in rows if t[2] is None or int(t[2]) > done_through] for rows in (before, after)
        )
    if before == after:
        return None
    removed = Counter(before) - Counter(after)
    added = Counter(after) - Counter(before)
    names = ("line_no", "status", "radio_pk", "outcome")
    return {
        "rows_changed": max(sum(removed.values()), sum(added.values())),
        "reviewed": [dict(zip(names, r, strict=True)) for r in list(removed.elements())[:DRIFT_EXAMPLES]],
        "now": [dict(zip(names, r, strict=True)) for r in list(added.elements())[:DRIFT_EXAMPLES]],
        "reviewed_summary": _summary(reviewed),
        "now_summary": _summary(current),
    }


def duplicate_key(batch: RadioImportBatch) -> str:
    """The identity :func:`find_duplicate` compares: file, system map and options."""
    return json.dumps(
        [batch.sha256, batch.system_map or {}, batch.options or {}], sort_keys=True, separators=(",", ":")
    )


def _lock_list(session: Session, batch: RadioImportBatch) -> None:
    """``pg_advisory_xact_lock`` on this list's :func:`duplicate_key`: one commit start of the
    same list at a time (a hash collision only serializes two unrelated starts)."""
    session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended("radio_import:" + duplicate_key(batch), 0)))
    )


def find_duplicate(session: Session, batch: RadioImportBatch) -> int | None:
    """The id of a committed batch (or one part way through committing) with this batch's
    file, system map and options.  A batch being reverted no longer counts."""
    for other in session.scalars(
        select(RadioImportBatch).where(
            RadioImportBatch.sha256 == batch.sha256,
            _live_batches(),
            RadioImportBatch.id != batch.id,
        )
    ):
        if (other.system_map or {}) == (batch.system_map or {}) and (other.options or {}) == (
            batch.options or {}
        ):
            return other.id
    return None


# ---------------------------------------------------------------------------------------
# commit
# ---------------------------------------------------------------------------------------


def commit(
    session: Session,
    batch_id: int,
    *,
    by: str | None = None,
    force: bool = False,
    now: datetime | None = None,
    chunk: int | None = CHUNK_RADIOS,
) -> CommitResult:
    """Apply a reviewed dry-run batch (module docstring).

    ``chunk`` radios per transaction (the default, :data:`CHUNK_RADIOS`): the session is
    committed after each chunk and at the end, and a run that stops part way (a crash, a
    drift refusal) is continued by calling this again.  ``chunk=None`` applies everything
    in the caller's transaction and does not commit the session.

    ``LookupError`` for an unknown batch, :class:`ImportStateError` when it is not a dry run
    (or predates stored records, or is being reverted), :class:`DuplicateImport`,
    :class:`PlanDrift`.
    """
    now = now or datetime.now(UTC)
    batch = _lock(session, batch_id)
    progress = _progress(batch)
    if progress is not None and progress.get("state") != COMMITTING:
        raise ImportStateError(f"batch {batch.id} is being reverted; run the revert again to finish it")
    if batch.status != "dry_run":
        raise ImportStateError(f"batch {batch.id} is {batch.status}; only a dry run can be committed")
    reviewed = batch.report or {}
    if "records" not in reviewed:
        raise ImportStateError(
            f"batch {batch.id} has no stored records (made before commit support); upload the list again"
        )
    if progress is None:
        # Two commits of the same list at once: each would pass the check before the other
        # is visible.  This lock, held until the first chunk (or the whole commit) is
        # committed — by then the batch is visibly committing — makes the second wait and
        # then see the first.
        _lock_list(session, batch)
        duplicate = find_duplicate(session, batch)
        if duplicate is not None and not force:
            raise DuplicateImport(batch.id, duplicate)
        forced, done_through = duplicate is not None, None
    else:
        # Resuming: the duplicate check was passed (or forced) when the commit started.
        forced, done_through = bool(progress.get("forced")), progress.get("cursor")
        # Dates the list leaves blank fall back to the first run's clock, not this one's.
        now = _when(progress.get("started_at")) or now

    options = batch.options or {}
    records = importer.load_records(reviewed["records"])
    result = importer.plan(
        session,
        records,
        source_format=batch.source_format,
        system_map=dict(batch.system_map or {}),
        now=now,
        shared_alias_min=int(options.get("shared_alias_min") or importer.SHARED_ALIAS_MIN),
    )
    drift = _drift(
        reviewed, importer.build_report(session, result, origin=batch.origin), done_through=done_through
    )
    if drift is not None:
        if progress is not None:
            drift["progress"] = _public_progress(progress)
        raise PlanDrift(batch.id, drift)

    # Everything a radio gets, in list order: each radio's changes depend on it alone, so the
    # radios can be applied a chunk at a time, in any grouping, with the same result.
    work: dict[int, list[tuple[importer.PlanRow, tuple[Any, ...]]]] = {}
    for row in result.rows:
        for decision in row.decisions:
            work.setdefault(decision[0], []).append((row, decision))
    pending = sorted(pk for pk in work if done_through is None or pk > int(done_through))

    if chunk is None:
        outcome = CommitResult.from_dict(batch.id, (progress or {}).get("totals"))
        outcome.forced = forced
        outcome.add(_apply_chunk(session, batch, pending, work, now=now, by=by, progress=progress))
        _finish_commit(session, batch, outcome, by=by, at=datetime.now(UTC), progress=progress)
        return outcome

    if progress is None:
        progress = {
            "state": COMMITTING,
            "started_at": now.isoformat(),
            "by": by,
            "forced": forced,
            "chunk": chunk,
            "radios_total": len(work),
            "radios_done": 0,
            "cursor": None,
            "chunks": 0,
            "max_chunk_seconds": 0.0,
            "totals": CommitResult(batch.id, forced=forced).as_dict(),
        }
    else:
        progress["resumed"] = int(progress.get("resumed") or 0) + 1
    _set_progress(batch, progress)
    for start in range(0, len(pending), chunk):
        if start:
            batch, progress = _relock(session, batch_id, COMMITTING)
        cursor = progress.get("cursor")
        pks = [pk for pk in pending[start : start + chunk] if cursor is None or pk > int(cursor)]
        if pks:  # (else a concurrent run of this commit got there first)
            began = time.monotonic()
            delta = _apply_chunk(session, batch, pks, work, now=now, by=by, progress=progress)
            session.flush()
            _advance(progress, delta, cursor=pks[-1], radios=len(pks), seconds=time.monotonic() - began)
            _set_progress(batch, progress)
        session.commit()
    if pending:
        batch, progress = _relock(session, batch_id, COMMITTING)
    outcome = CommitResult.from_dict(batch.id, progress.get("totals"))
    outcome.forced = forced
    _finish_commit(session, batch, outcome, by=by, at=datetime.now(UTC), progress=progress, hooks=False)
    session.commit()
    # The hooks write radio rows too (P4's suggestions): in their own chunked transactions,
    # so the commit's one-chunk bound on radio locks holds for them as well.
    for name, hook in COMMIT_HOOKS.items():
        try:
            hook(session, batch, commit=True)
            session.commit()
        except Exception:  # noqa: BLE001 - the import is committed; a hook is a refresh
            session.rollback()
            log.exception("import %s committed, but its %s hook failed", batch_id, name)
    return outcome


def _public_progress(progress: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in progress.items() if k != "totals"}


def _relock(session: Session, batch_id: int, state: str) -> tuple[RadioImportBatch, dict[str, Any]]:
    """Lock the batch again for the next chunk; refuse if someone else moved it on."""
    batch = _lock(session, batch_id)
    progress = _progress(batch)
    if progress is None or progress.get("state") != state:
        raise ImportStateError(
            f"batch {batch.id} is {batch.status} and no longer {state}: another run finished or changed it"
        )
    return batch, progress


def _advance(progress: dict[str, Any], delta: Any, *, cursor: int, radios: int, seconds: float) -> None:
    """Fold one committed chunk into the batch's progress record."""
    totals = type(delta).from_dict(delta.batch_id, progress.get("totals"))
    totals.add(delta)
    progress["totals"] = totals.as_dict()
    progress["cursor"] = cursor
    progress["radios_done"] = int(progress.get("radios_done") or 0) + radios
    progress["chunks"] = int(progress.get("chunks") or 0) + 1
    progress["max_chunk_seconds"] = round(max(float(progress.get("max_chunk_seconds") or 0), seconds), 3)


def _apply_chunk(
    session: Session,
    batch: RadioImportBatch,
    pks: list[int],
    work: dict[int, list[tuple[importer.PlanRow, tuple[Any, ...]]]],
    *,
    now: datetime,
    by: str | None,
    progress: dict[str, Any] | None,
) -> CommitResult:
    """Apply the plan to the radios ``pks`` (one transaction's worth) and record the change
    rows; returns what this chunk did."""
    radios = _lock_radios(session, pks)
    outcome = CommitResult(batch.id)
    before: dict[int, dict[str, str | None]] = {}
    candidates: dict[tuple[int, str], dict[str, Any]] = {}
    sightings: dict[int, dict[str, Any]] = {}
    owner: dict[int, int] = {}

    def drifted(detail: dict[str, Any]) -> PlanDrift:
        if progress is not None:
            detail["progress"] = _public_progress(progress)
        return PlanDrift(batch.id, {"rows_changed": 1, "reviewed": [], "now": [], **detail})

    for pk in pks:
        radio = radios.get(pk)
        if radio is None:
            raise drifted({"note": f"radio {pk} disappeared"})
        before[pk] = _alias_state(radio)
        for row, (_, planned, reason, _, _) in work[pk]:
            record = row.record
            at = record.last_heard or now
            value = clean(record.alias)
            decision = apply_alias(
                session,
                radio,
                value,
                source="import",
                confidence=record.confidence,
                at=at,
                by=by,
                batch_id=batch.id,
            )
            if decision.outcome != planned:
                raise drifted(
                    {
                        "reviewed": [{"line_no": record.line_no, "radio_pk": pk, "outcome": planned}],
                        "now": [{"line_no": record.line_no, "radio_pk": pk, "outcome": decision.outcome}],
                        "note": "a concurrent write changed a radio while the batch applied",
                    }
                )
            outcome.alias_decisions[importer._outcome_label(planned, reason)] += 1
            if value is not None:
                span = candidates.setdefault(
                    (pk, value), {"value": value, "count": 0, "first": None, "last": None}
                )
                span["confidence"] = record.confidence
                _widen(span, at)
            sighting_id = upsert_sighting(
                session,
                pk,
                source="import",
                at=record.last_heard,
                site_id=row.site_id,
                site_text=None if row.site_id else (record.site_text or record.site_name),
                wacn=record.wacn,
                tgid=record.tgid,
                batch_id=batch.id,
            )
            owner[sighting_id] = pk
            span = sightings.setdefault(
                sighting_id, {"id": sighting_id, "count": 0, "first": None, "last": None}
            )
            _widen(span, record.last_heard)
            # The descriptive fields as the newest of this batch's reports left them.
            last = _when(span.get("described_at"))
            if last is None or record.last_heard is None or record.last_heard >= last:
                span["described_at"] = _iso(record.last_heard) or span.get("described_at")
                for name, value_ in zip(DESCRIPTIVE, (record.tgid, record.wacn), strict=True):
                    if value_ is not None:
                        span[name] = value_

    changes: list[RadioImportChange] = []
    for pk, old in before.items():
        new = _alias_state(radios[pk])
        if new == old:
            continue
        outcome.radios_changed += 1
        changes.extend(
            RadioImportChange(
                batch_id=batch.id, radio_pk=pk, field=name, old_value=old[name], new_value=new[name]
            )
            for name in ALIAS_FIELDS
        )
    changes.extend(
        RadioImportChange(
            batch_id=batch.id, radio_pk=pk, field=CANDIDATE, new_value=json.dumps(span, sort_keys=True)
        )
        for (pk, _), span in candidates.items()
    )
    changes.extend(
        RadioImportChange(
            batch_id=batch.id, radio_pk=owner[sid], field=SIGHTING, new_value=json.dumps(span, sort_keys=True)
        )
        for sid, span in sightings.items()
    )
    session.add_all(changes)
    outcome.candidates, outcome.sightings = len(candidates), len(sightings)
    return outcome


def _finish_commit(
    session: Session,
    batch: RadioImportBatch,
    outcome: CommitResult,
    *,
    by: str | None,
    at: datetime,
    progress: dict[str, Any] | None,
    hooks: bool = True,
) -> None:
    """Mark the batch committed, audit it and (``hooks``) run :data:`COMMIT_HOOKS` in this
    final transaction."""
    batch.status = "committed"
    batch.committed_at = at
    record: dict[str, Any] = {"by": by, "at": at.isoformat(), **outcome.as_dict()}
    if progress is not None:
        record.update(
            {
                k: progress[k]
                for k in ("started_at", "chunk", "chunks", "max_chunk_seconds", "resumed")
                if progress.get(k) is not None
            }
        )
    _set_progress(batch, None)
    batch.report = {**(batch.report or {}), "commit": record}
    activity.record(
        session,
        source="import",
        level="info",
        kind="radio.import_committed",
        message=(
            f"Radio list import {batch.id} committed: {outcome.radios_changed} alias(es) changed, "
            f"{outcome.sightings} external sighting row(s)"
        ),
        meta={**outcome.as_dict(), "by": by, "origin": batch.origin},
    )
    session.flush()
    if hooks:
        for hook in COMMIT_HOOKS.values():
            hook(session, batch, commit=False)


# ---------------------------------------------------------------------------------------
# revert
# ---------------------------------------------------------------------------------------


#: another batch's share of a row: ``(batch_id, committed_at, contribution)``
Share = tuple[int, datetime | None, dict[str, Any]]
_EPOCH = datetime.min.replace(tzinfo=UTC)


def _contributions(
    session: Session, field_: str, radio_pks: Iterable[int], exclude: int
) -> list[tuple[int, Share]]:
    """``(radio_pk, share)`` for every *other* live batch's ``field_`` change rows (committed,
    or part way through committing — the newest of all — but not one being reverted)."""
    pks = sorted(set(radio_pks))
    out: list[tuple[int, Share]] = []
    for start in range(0, len(pks), CHUNK):
        for radio_pk, batch_id, committed_at, raw in session.execute(
            select(
                RadioImportChange.radio_pk,
                RadioImportChange.batch_id,
                func.coalesce(RadioImportBatch.committed_at, func.now()),
                RadioImportChange.new_value,
            )
            .join(RadioImportBatch, RadioImportBatch.id == RadioImportChange.batch_id)
            .where(
                RadioImportChange.field == field_,
                RadioImportChange.radio_pk.in_(pks[start : start + CHUNK]),
                _live_batches(),
                RadioImportBatch.id != exclude,
            )
        ):
            out.append((radio_pk, (batch_id, committed_at, json.loads(raw or "{}"))))
    return out


def _newest(others: list[Share]) -> int:
    """The batch that claims a shared row: the most recently committed one."""
    return max(others, key=lambda item: (item[1] or _EPOCH, item[0]))[0]


def _span(others: list[Share]) -> tuple[datetime | None, datetime | None]:
    firsts = [d for _, _, c in others if (d := _when(c.get("first"))) is not None]
    lasts = [d for _, _, c in others if (d := _when(c.get("last"))) is not None]
    return (min(firsts) if firsts else None, max(lasts) if lasts else None)


def _restore_target(
    session: Session, pk: int, old: dict[str, str | None], seen: set[int]
) -> dict[str, str | None]:
    """``old``, unless a reverted batch wrote it: then what that batch replaced, recursively.
    A batch part way through its own revert counts as reverted for the radios it has passed."""
    while old.get("alias_batch_id") is not None:
        prior = int(old["alias_batch_id"])  # type: ignore[arg-type]
        if prior in seen:
            break
        found = session.execute(
            select(RadioImportBatch.status, RadioImportBatch.report["progress"]).where(
                RadioImportBatch.id == prior
            )
        ).first()
        status, progress = found if found is not None else (None, None)
        passed = (
            isinstance(progress, dict)
            and progress.get("state") == REVERTING
            and progress.get("cursor") is not None
            and pk <= int(progress["cursor"])
        )
        if status != "reverted" and not passed:
            break
        seen.add(prior)
        rows = session.execute(
            select(RadioImportChange.field, RadioImportChange.old_value).where(
                RadioImportChange.batch_id == prior,
                RadioImportChange.radio_pk == pk,
                RadioImportChange.field.in_(ALIAS_FIELDS),
            )
        ).all()
        if not rows:
            break
        old = {name: None for name in ALIAS_FIELDS} | dict(rows)
    return old


def revert(
    session: Session,
    batch_id: int,
    *,
    by: str | None = None,
    now: datetime | None = None,
    chunk: int | None = CHUNK_RADIOS,
) -> RevertResult:
    """Take a committed batch back (module docstring) — or the part of a chunked commit
    that got done before it stopped.

    ``chunk`` radios per transaction (the default, :data:`CHUNK_RADIOS`), in ascending radio
    row order: the session is committed after each chunk and at the end, and a revert that
    stops part way is continued by calling this again.  ``chunk=None`` takes the batch back
    in the caller's transaction and does not commit the session.

    ``LookupError`` for an unknown batch, :class:`ImportStateError` when it is not committed
    (nor part way through committing or reverting).
    """
    now = now or datetime.now(UTC)
    batch = _lock(session, batch_id)
    progress = _progress(batch)
    state = progress.get("state") if progress else None
    if state != REVERTING and not (
        batch.status == "committed" or (batch.status == "dry_run" and state == COMMITTING)
    ):
        raise ImportStateError(f"batch {batch.id} is {batch.status}; only a committed batch can be reverted")
    if state != REVERTING:
        radios_total = session.scalar(
            select(func.count(distinct(RadioImportChange.radio_pk))).where(
                RadioImportChange.batch_id == batch.id
            )
        )
        progress = {
            "state": REVERTING,
            "started_at": now.isoformat(),
            "by": by,
            "chunk": chunk,
            "radios_total": int(radios_total or 0),
            "radios_done": 0,
            "cursor": None,
            "chunks": 0,
            "max_chunk_seconds": 0.0,
            "totals": RevertResult(batch.id).as_dict(),
            # a revert of a commit that stopped part way
            **({"partial_commit": _public_progress(progress or {})} if state == COMMITTING else {}),
        }
    else:
        assert progress is not None
        progress["resumed"] = int(progress.get("resumed") or 0) + 1
    _set_progress(batch, progress)
    while True:
        cursor = progress.get("cursor")
        query = (
            select(RadioImportChange.radio_pk)
            .where(RadioImportChange.batch_id == batch.id)
            .group_by(RadioImportChange.radio_pk)
            .order_by(RadioImportChange.radio_pk)
        )
        if cursor is not None:
            query = query.where(RadioImportChange.radio_pk > int(cursor))
        if chunk is not None:
            query = query.limit(chunk)
        pks = list(session.scalars(query))
        if not pks:
            break
        began = time.monotonic()
        delta = _revert_chunk(session, batch, pks, by=by)
        session.flush()
        _advance(progress, delta, cursor=pks[-1], radios=len(pks), seconds=time.monotonic() - began)
        _set_progress(batch, progress)
        if chunk is None:
            break
        session.commit()
        batch, progress = _relock(session, batch_id, REVERTING)
    result = RevertResult.from_dict(batch.id, progress.get("totals"))
    _finish_revert(session, batch, result, by=by, at=now, progress=progress)
    if chunk is not None:
        session.commit()
    return result


def _revert_chunk(
    session: Session, batch: RadioImportBatch, pks: list[int], *, by: str | None
) -> RevertResult:
    """Take the batch's share back from the radios ``pks`` (one transaction's worth)."""
    result = RevertResult(batch.id)
    radios = _lock_radios(session, pks)
    rows = session.scalars(
        select(RadioImportChange)
        .where(RadioImportChange.batch_id == batch.id, RadioImportChange.radio_pk.in_(pks))
        .order_by(RadioImportChange.id)
    ).all()

    # ---- aliases
    alias_old: dict[int, dict[str, str | None]] = {}
    alias_new: dict[int, dict[str, str | None]] = {}
    for change in rows:
        if change.field in ALIAS_FIELDS:
            alias_old.setdefault(change.radio_pk, {})[change.field] = change.old_value
            alias_new.setdefault(change.radio_pk, {})[change.field] = change.new_value
    # Other live batches' candidate shares, by radio and value: one that still proposes the
    # value this batch wrote takes the alias over instead of losing it (below).
    mine = [(c.radio_pk, json.loads(c.new_value or "{}")) for c in rows if c.field == CANDIDATE]
    others: dict[tuple[int, str], list[Share]] = {}
    for pk, item in _contributions(session, CANDIDATE, (pk for pk, _ in mine), batch.id):
        others.setdefault((pk, item[2].get("value")), []).append(item)
    for pk in sorted(alias_new):
        radio = radios.get(pk)
        if radio is None:
            result.radios_missing += 1
            continue
        held = _alias_state(radio)
        new = alias_new[pk]
        if any(held[name] != new.get(name) for name in ("alias", "alias_source", "alias_batch_id")):
            result.aliases_kept += 1  # a later edit owns the alias now
            continue
        target = _restore_target(session, pk, alias_old[pk], {batch.id})
        still = others.get((pk, clean(held["alias"]) or ""), [])
        if still and clean(target.get("alias")) != clean(held["alias"]):
            # A newer (or older) batch that is still committed reported the same value; it
            # recorded ``no_change`` because this batch had already written it.  The alias
            # stays, now claimed by that batch, and a change row under that batch records the
            # hand-over so that reverting it later restores what this revert would have.
            heir = _newest(still)
            handed = {**held, "alias_batch_id": str(heir)}
            _set_alias_state(radio, handed)
            session.add_all(
                RadioImportChange(
                    batch_id=heir, radio_pk=pk, field=name, old_value=target.get(name), new_value=handed[name]
                )
                for name in ALIAS_FIELDS
            )
            result.aliases_handed_over += 1
            activity.record(
                session,
                source="system",
                level="info",
                kind="radio.alias_changed",
                message=f"Radio {radio.radio_id} alias {held['alias']} kept: import {heir} also "
                f"reported it (import {batch.id} reverted)",
                meta={
                    "radio": pk,
                    "old": held["alias"],
                    "old_source": held["alias_source"],
                    "new": held["alias"],
                    "source": held["alias_source"],
                    "reason": "import_reverted_handed_over",
                    "by": by,
                    "batch_id": batch.id,
                    "heir_batch_id": heir,
                },
                notify_bus=False,
            )
            continue
        _set_alias_state(radio, target)
        result.aliases_restored += 1
        activity.record(
            session,
            source="system",
            level="info",
            kind="radio.alias_changed",
            message=f"Radio {radio.radio_id} alias {held['alias'] or '(none)'} -> "
            f"{target.get('alias') or '(none)'} (import {batch.id} reverted)",
            meta={
                "radio": pk,
                "old": held["alias"],
                "old_source": held["alias_source"],
                "new": target.get("alias"),
                "source": target.get("alias_source"),
                "reason": "import_reverted",
                "by": by,
                "batch_id": batch.id,
            },
            notify_bus=False,
        )

    # ---- candidates (``mine`` / ``others`` read above)
    for pk, share in mine:
        row = session.scalar(
            select(RadioAliasCandidate)
            .where(
                RadioAliasCandidate.radio_pk == pk,
                RadioAliasCandidate.source == "import",
                RadioAliasCandidate.value == share["value"],
            )
            .with_for_update()
        )
        if row is None:
            continue
        rest = others.get((pk, share["value"]), [])
        remaining = int(row.sightings) - int(share["count"])
        if remaining <= 0:
            session.delete(row)
            result.candidates_deleted += 1
            continue
        row.sightings = remaining
        if rest:
            row.batch_id = _newest(rest)
            if sum(int(o[2]["count"]) for o in rest) == remaining:
                row.first_seen_at, row.last_seen_at = _span(rest)
                newest = max(rest, key=lambda o: (_when(o[2].get("last")) or _EPOCH, o[1] or _EPOCH))
                row.confidence = newest[2].get("confidence") or row.confidence
        elif row.batch_id == batch.id:
            row.batch_id = None
        result.candidates_reduced += 1

    # ---- sightings
    mine_s = [json.loads(c.new_value or "{}") for c in rows if c.field == SIGHTING]
    by_id: dict[int, list[Share]] = {}
    for _, item in _contributions(
        session, SIGHTING, (c.radio_pk for c in rows if c.field == SIGHTING), batch.id
    ):
        by_id.setdefault(int(item[2]["id"]), []).append(item)
    for share in mine_s:
        row = session.scalar(
            select(RadioSighting).where(RadioSighting.id == int(share["id"])).with_for_update()
        )
        if row is None:
            continue
        rest = by_id.get(row.id, [])
        remaining = int(row.count) - int(share["count"])
        if remaining <= 0:
            session.delete(row)
            result.sightings_deleted += 1
            continue
        row.count = remaining
        if rest:
            row.batch_id = _newest(rest)
            if sum(int(o[2]["count"]) for o in rest) == remaining:
                row.first_at, row.last_at = _span(rest)
                # Newest report first; each field keeps the newest value anyone reported.
                ordered = sorted(
                    rest,
                    key=lambda o: (_when(o[2].get("described_at")) or _EPOCH, o[1] or _EPOCH),
                    reverse=True,
                )
                for name in DESCRIPTIVE:
                    setattr(
                        row, name, next((o[2][name] for o in ordered if o[2].get(name) is not None), None)
                    )
        elif row.batch_id == batch.id:
            row.batch_id = None
        result.sightings_reduced += 1

    return result


def _finish_revert(
    session: Session,
    batch: RadioImportBatch,
    result: RevertResult,
    *,
    by: str | None,
    at: datetime,
    progress: dict[str, Any],
) -> None:
    """Mark the batch reverted and audit it."""
    record: dict[str, Any] = {"by": by, "at": at.isoformat(), **result.as_dict()}
    record.update(
        {
            k: progress[k]
            for k in ("chunk", "chunks", "max_chunk_seconds", "resumed", "partial_commit")
            if progress.get(k) is not None
        }
    )
    batch.status = "reverted"
    batch.reverted_at = at
    _set_progress(batch, None)
    batch.report = {**(batch.report or {}), "revert": record}
    activity.record(
        session,
        source="import",
        level="info",
        kind="radio.import_reverted",
        message=(
            f"Radio list import {batch.id} reverted: {result.aliases_restored} alias(es) restored, "
            f"{result.aliases_kept} kept (edited since)"
        ),
        meta={**result.as_dict(), "by": by, "origin": batch.origin},
    )
    session.flush()
