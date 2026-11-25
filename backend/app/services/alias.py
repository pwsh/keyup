"""The one rule for which alias a radio carries (P1).

Several sources propose a name for a radio: an operator types one in (``manual``), the
radio says its own on air (``talker``), a radio list is imported (``import``), a recorder
playlist is imported (``playlist``), a recorder sends one with a call (``recorder``).
:func:`apply_alias` is the only code that decides whether a proposal replaces
``radios.alias``; every writer except ingest's fill-only path goes through it.  Ingest
keeps its single ``coalesce`` upsert on the hot path and marks what it filled as
``recorder`` (:func:`app.ingest.service.upsert_radio`).

The decision itself is :func:`decide`, a pure function over the current and incoming
values, so the whole table of cases is testable without a database.  In order:

1. ``manual`` is never replaced except by ``manual``.  An operator clearing the alias
   (``PATCH`` with ``alias: null``) clears its source too, so automation may fill it again.
2. **Truncation extension**: when the current value is known to be cut at seven characters
   (confidence ``head7``, or exactly seven characters long and not known to be ``full``)
   and the incoming value is longer and starts with it, the incoming value replaces it
   whatever the ranks — except over ``manual``.
3. A higher-ranked source replaces a lower one.  Rank: ``manual`` 3 > ``talker`` 2 >
   ``import`` 1 = ``playlist`` 1 > ``recorder`` 0; a legacy alias with no source ranks as
   ``recorder``.
4. Equal rank: a value that extends the current one wins and a value the current one
   extends loses; otherwise, for ``import`` and ``playlist``, the newer ``at`` wins.
   ``talker`` and ``recorder`` ties keep the current value (P2's consensus rule decides
   between on-air aliases; ingest only ever fills) — unless the caller *is* that consensus
   rule (``consensus=True``, :mod:`app.services.alias_promotion`), in which case the
   consensus value replaces the current talker alias.  ``manual`` over ``manual`` applies.
5. A lower-ranked source never replaces; its value is kept as a candidate only.

Whatever the outcome, every non-empty value is upserted into ``radio_alias_candidates``
(unless the caller has already counted it there, ``record=False``), so nothing a source
proposed is lost and the radio page can show where sources disagree.
An applied change is audited as one ``radio.alias_changed`` activity row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import activity
from app.models import ALIAS_CONFIDENCES, ALIAS_SOURCES, Radio, RadioAliasCandidate
from app.services.alias_quality import HEAD7, clean, is_truncated, normalise

#: Strength of each source's claim; see the module docstring.
ALIAS_RANK: dict[str, int] = {"manual": 3, "talker": 2, "import": 1, "playlist": 1, "recorder": 0}
#: Equal-rank sources where the newer report wins a tie that extension does not settle.
NEWER_WINS = frozenset({"import", "playlist"})

Outcome = Literal["applied", "kept", "candidate_only", "no_change"]
#: Why :func:`decide` chose its outcome — the importer's report counts these.
Reason = Literal[
    "empty",
    "cleared",
    "same_value",
    "stronger_source",
    "manual_lock",
    "truncation_extension",
    "higher_rank",
    "extends",
    "kept_longer",
    "newer",
    "older",
    "tie",
    "manual",
    "lower_rank",
    "consensus",
]

ACTIVITY_KIND = "radio.alias_changed"

def rank(source: str | None) -> int:
    """A source's rank; an unknown or legacy (``None``) source ranks lowest."""
    return ALIAS_RANK.get(source or "recorder", 0)


@dataclass(frozen=True)
class AliasDecision:
    """What :func:`apply_alias` did, and why."""

    outcome: Outcome
    reason: Reason
    old: str | None = None
    old_source: str | None = None
    new: str | None = None
    source: str | None = None

    @property
    def changed(self) -> bool:
        return self.outcome == "applied"


def decide(
    *,
    current: str | None,
    current_source: str | None,
    current_confidence: str | None,
    current_at: datetime | None,
    value: str | None,
    source: str,
    at: datetime | None,
    consensus: bool = False,
) -> tuple[Outcome, Reason]:
    """The rule table (module docstring), with no database: ``(outcome, reason)``."""
    value = clean(value)
    current = clean(current)
    if value is None:
        # Only an operator clears an alias; a source with nothing to say says nothing.
        if source == "manual" and (current is not None or current_source is not None):
            return "applied", "cleared"
        return "no_change", "empty"
    if current is None:
        return "applied", "empty"
    incoming_rank, current_rank = rank(source), rank(current_source)
    if normalise(value) == normalise(current):
        # The same alias from a stronger source takes over the provenance (an operator
        # confirming an imported value locks it); otherwise nothing to do.
        if incoming_rank > current_rank or (source == "manual" and value != current):
            return "applied", "stronger_source"
        return "no_change", "same_value"
    if current_source == "manual" and source != "manual":
        return "kept", "manual_lock"
    new_norm, cur_norm = normalise(value), normalise(current)
    extends = len(new_norm) > len(cur_norm) and new_norm.startswith(cur_norm)
    if extends and is_truncated(current, current_confidence):
        return "applied", "truncation_extension"
    if incoming_rank > current_rank:
        return "applied", "higher_rank"
    if incoming_rank < current_rank:
        return "candidate_only", "lower_rank"
    # Equal rank.
    if source == "manual":
        return "applied", "manual"
    if extends:
        return "applied", "extends"
    if len(cur_norm) > len(new_norm) and cur_norm.startswith(new_norm):
        return "kept", "kept_longer"
    if source in NEWER_WINS:  # equal rank, so the current source is one of them too
        if current_at is None or (at is not None and at >= current_at):
            return "applied", "newer"
        return "kept", "older"
    if consensus and source == "talker":
        # The on-air consensus has moved on (a reprogrammed radio): it decides talker ties.
        return "applied", "consensus"
    return "kept", "tie"


def _candidate_upsert(rows: list[dict[str, object]]):  # noqa: ANN202 - an Insert
    """The ``INSERT … ON CONFLICT`` that adds ``rows`` to ``radio_alias_candidates``.

    A conflicting row keeps the earliest first sighting and the latest last one, and adds
    the sightings.  ``rows`` must not repeat a ``(radio_pk, source, value)``.
    """
    excluded_first = text("excluded.first_seen_at")
    excluded_last = text("excluded.last_seen_at")
    return (
        pg_insert(RadioAliasCandidate)
        .values(rows)
        .on_conflict_do_update(
            constraint="uq_radio_alias_candidates_radio_source_value",
            set_={
                "confidence": text("excluded.confidence"),
                "first_seen_at": func.least(
                    func.coalesce(RadioAliasCandidate.first_seen_at, excluded_first), excluded_first
                ),
                "last_seen_at": func.greatest(
                    func.coalesce(RadioAliasCandidate.last_seen_at, excluded_last), excluded_last
                ),
                "sightings": RadioAliasCandidate.sightings + text("excluded.sightings"),
                "batch_id": func.coalesce(text("excluded.batch_id"), RadioAliasCandidate.batch_id),
            },
        )
    )


def candidate_row(
    radio_pk: int,
    value: str,
    *,
    source: str,
    confidence: str,
    at: datetime,
    batch_id: int | None = None,
    sightings: int = 1,
    first_at: datetime | None = None,
) -> dict[str, object]:
    """One row for :func:`record_candidates`."""
    return {
        "radio_pk": radio_pk,
        "source": source,
        "value": value,
        "confidence": confidence,
        "first_seen_at": first_at or at,
        "last_seen_at": at,
        "sightings": sightings,
        "batch_id": batch_id,
    }


def record_candidate(
    session: Session,
    radio_pk: int,
    value: str,
    *,
    source: str,
    confidence: str,
    at: datetime,
    batch_id: int | None = None,
    sightings: int = 1,
    first_at: datetime | None = None,
) -> None:
    """Upsert one ``radio_alias_candidates`` row, counting the sighting(s)."""
    row = candidate_row(
        radio_pk,
        value,
        source=source,
        confidence=confidence,
        at=at,
        batch_id=batch_id,
        sightings=sightings,
        first_at=first_at,
    )
    session.execute(_candidate_upsert([row]))


#: Rows per ``INSERT`` in :func:`record_candidates` — well under PostgreSQL's 65535
#: bind-parameter ceiling at eight columns a row.
CANDIDATE_CHUNK = 1000


def record_candidates(session: Session, rows: list[dict[str, object]]) -> None:
    """:func:`record_candidate` for many rows (built by :func:`candidate_row`) at once."""
    for start in range(0, len(rows), CANDIDATE_CHUNK):
        session.execute(_candidate_upsert(rows[start : start + CANDIDATE_CHUNK]))


def apply_alias(
    session: Session,
    radio: Radio,
    value: str | None,
    *,
    source: str,
    confidence: str = "unknown",
    at: datetime | None = None,
    by: str | None = None,
    batch_id: int | None = None,
    consensus: bool = False,
    record: bool = True,
) -> AliasDecision:
    """Propose ``value`` as ``radio``'s alias from ``source``; apply it if the rules say so.

    Writes ``radio`` (an ORM row in ``session``) in place when the outcome is ``applied``,
    records the value as a candidate whatever the outcome (unless ``record=False``: the
    promotion job has already counted every sighting), and audits an applied change.
    ``consensus=True`` lets an on-air consensus settle a ``talker`` tie (:func:`decide`).
    Does not commit.
    """
    if source not in ALIAS_SOURCES:
        raise ValueError(f"unknown alias source {source!r}")
    if confidence not in ALIAS_CONFIDENCES:
        raise ValueError(f"unknown alias confidence {confidence!r}")
    if source == "manual":
        confidence = "full"
    at = at or datetime.now(UTC)
    value = clean(value)
    old, old_source = radio.alias, radio.alias_source
    outcome, reason = decide(
        current=old,
        current_source=old_source,
        current_confidence=radio.alias_confidence,
        current_at=radio.alias_updated_at,
        value=value,
        source=source,
        at=at,
        consensus=consensus,
    )
    if record and value is not None and radio.id is not None:
        record_candidate(
            session, radio.id, value, source=source, confidence=confidence, at=at, batch_id=batch_id
        )
    decision = AliasDecision(outcome, reason, old=old, old_source=old_source, new=value, source=source)
    if outcome != "applied":
        return decision
    if value is None:
        radio.alias = radio.alias_source = radio.alias_confidence = None
    else:
        radio.alias, radio.alias_source, radio.alias_confidence = value, source, confidence
    radio.alias_updated_at = at
    radio.alias_batch_id = batch_id
    activity.record(
        session,
        source="system",
        level="info",
        kind=ACTIVITY_KIND,
        message=f"Radio {radio.radio_id} alias {old or '(none)'} -> {value or '(none)'} ({source})",
        meta={
            "radio": radio.id,
            "old": old,
            "old_source": old_source,
            "new": value,
            "source": source,
            "reason": reason,
            "by": by,
            "batch_id": batch_id,
        },
        # An operator's edit is news on the live feed; an importer's thousand are not.
        notify_bus=source == "manual",
    )
    return decision


__all__ = [
    "ACTIVITY_KIND",
    "ALIAS_RANK",
    "HEAD7",
    "AliasDecision",
    "apply_alias",
    "candidate_row",
    "clean",
    "decide",
    "is_truncated",
    "normalise",
    "rank",
    "record_candidate",
    "record_candidates",
]
