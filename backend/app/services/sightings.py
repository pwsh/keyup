"""Radio sightings (P5): where a radio was heard, and where an outside list says it was.

Two kinds of fact, kept apart on purpose:

* **heard** (``call``, ``event``) — the archive itself stored a call from the radio or a
  control-channel message about it.  Ingest moves ``radios.last_seen_at`` /
  ``last_site_id`` / ``last_tgid`` (and, for a call, ``call_count``) in the upsert it
  already issues; :func:`last_heard_values` is the rule for which of those columns a
  sighting may set.
* **external** (``import``) — a third party's list reporting that a radio was at a site.
  Nobody here heard it, so it is stored as a ``radio_sightings`` row (labelled "reported by
  an external list, not heard here") and never touches the radio row at all:
  :func:`last_heard_values` returns nothing for it, and :func:`upsert_sighting` writes only
  ``radio_sightings``, whatever the source.

Everything here is staff-only; nothing is serialised to a guest.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import case, func, literal_column, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import SIGHTING_SOURCES, RadioSighting

__all__ = [
    "EXTERNAL_SOURCES",
    "HEARD_SOURCES",
    "is_heard",
    "last_heard_values",
    "upsert_sighting",
]

#: sources the archive heard itself: they may move the radio's own "last heard" columns
HEARD_SOURCES = frozenset({"call", "event"})
#: sources that are someone else's report: they never move anything on ``radios``
EXTERNAL_SOURCES = frozenset({"import"})


def _check(source: str) -> None:
    if source not in SIGHTING_SOURCES:
        raise ValueError(f"unknown sighting source {source!r}; expected one of {SIGHTING_SOURCES}")


def is_heard(source: str) -> bool:
    """Whether a sighting of ``source`` is the archive's own hearing (not an outside report)."""
    _check(source)
    return source in HEARD_SOURCES


def last_heard_values(source: str, *, site_id: int | None, tgid: int | None) -> dict[str, int]:
    """The ``radios.last_site_id`` / ``last_tgid`` values a sighting of ``source`` may write.

    Empty for an ``import``: an external list's report of a site or talkgroup is a
    ``radio_sightings`` row, never the radio's "last heard".  A ``None`` is left out, so a
    sighting that does not know its site keeps the one already stored.
    """
    if not is_heard(source):
        return {}
    return {
        column: value
        for column, value in (("last_site_id", site_id), ("last_tgid", tgid))
        if value is not None
    }


def upsert_sighting(
    session: Session,
    radio_pk: int,
    *,
    source: str,
    at: datetime | None = None,
    site_id: int | None = None,
    site_text: str | None = None,
    system_p25: int | None = None,
    wacn: int | None = None,
    nac: int | None = None,
    tgid: int | None = None,
    control_frequency_hz: int | None = None,
    count: int = 1,
    batch_id: int | None = None,
    first_at: datetime | None = None,
) -> int:
    """Fold one sighting into its rolling ``radio_sightings`` row; returns the row id.

    One row per ``(radio_pk, source, site_id or 0, site_text or '')``: ``first_at`` /
    ``last_at`` widen (NULL ``at`` — an import row with no usable date — widens nothing),
    ``count`` adds up, and the descriptive fields (``tgid``, ``nac``, …) follow the newest
    sighting, keeping the stored value where the newcomer has none.  ``first_at`` (default
    ``at``) lets a caller fold a whole group of sightings at once — ``count`` of them, the
    oldest at ``first_at`` and the newest at ``at`` (:mod:`app.services.sighting_fold`).
    An ``import`` must name
    its ``batch_id`` (a revert removes the batch's rows) and the row is claimed by the
    newest batch that reports it; a heard sighting must not carry one.

    Writes ``radio_sightings`` only — never ``radios`` — for every source.
    """
    _check(source)
    if source in EXTERNAL_SOURCES and batch_id is None:
        raise ValueError(f"a {source!r} sighting needs the batch_id that reported it")
    if source in HEARD_SOURCES and batch_id is not None:
        raise ValueError(f"a {source!r} sighting is heard here and has no import batch")

    insert = pg_insert(RadioSighting).values(
        radio_pk=radio_pk,
        source=source,
        batch_id=batch_id,
        site_id=site_id,
        site_text=site_text,
        system_p25=system_p25,
        wacn=wacn,
        nac=nac,
        tgid=tgid,
        control_frequency_hz=control_frequency_hz,
        first_at=at if first_at is None else first_at,
        last_at=at,
        count=count,
    )
    new = insert.excluded
    newer = or_(
        new.last_at.is_(None),
        RadioSighting.last_at.is_(None),
        new.last_at >= RadioSighting.last_at,
    )

    def newest(name: str):  # noqa: ANN202 - a SQL expression
        stored = getattr(RadioSighting, name)
        return case((newer, func.coalesce(getattr(new, name), stored)), else_=stored)

    stmt = insert.on_conflict_do_update(
        # The literal defaults must match the index expression exactly; a bound parameter
        # would not, and PostgreSQL would find no unique index to infer.
        index_elements=[
            RadioSighting.radio_pk,
            RadioSighting.source,
            func.coalesce(RadioSighting.site_id, literal_column("0")),
            func.coalesce(RadioSighting.site_text, literal_column("''")),
        ],
        set_={
            # LEAST/GREATEST skip NULLs, so an undated report widens nothing.
            "first_at": func.least(RadioSighting.first_at, new.first_at),
            "last_at": func.greatest(RadioSighting.last_at, new.last_at),
            "count": RadioSighting.count + new.count,
            "tgid": newest("tgid"),
            "system_p25": newest("system_p25"),
            "wacn": newest("wacn"),
            "nac": newest("nac"),
            "control_frequency_hz": newest("control_frequency_hz"),
            "batch_id": func.coalesce(new.batch_id, RadioSighting.batch_id),
        },
    ).returning(RadioSighting.id)
    return session.execute(stmt).scalar_one()
