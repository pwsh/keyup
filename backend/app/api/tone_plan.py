"""The tone plan: which tones mean who was paged (docs/TONE_PAGES.md).

``GET /api/tone-plan`` is readable by anybody who can read the archive — the labels are on
every paged call already.  Writing it, the suggestions and the re-match are admin actions:
an edit changes what every page alert fires on.

An edit does not rewrite the calls already matched; ``POST /api/tone-plan/rematch``
re-runs the matcher over the last ``days`` from the tones stored on each call (no audio is
read), and ``keyup pages rematch`` does the same for any range.  Accepting a suggestion
re-matches the calls that carried that pair, so they read the new label at once.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import AdminPrincipal, OptionalPrincipal
from app.db import get_session
from app.models import Call, CallPage, System, Talkgroup, TonePlanEntry
from app.runtime_settings import effective_settings
from app.schemas import (
    TonePlanEntryIn,
    TonePlanEntryOut,
    ToneRematchIn,
    ToneRematchOut,
    ToneSuggestionAccept,
    ToneSuggestionOut,
)
from app.services import pages as page_service

router = APIRouter(prefix="/tone-plan", tags=["tone plan"])
DbSession = Annotated[Session, Depends(get_session)]

#: How far back an entry's page count looks.
COUNT_DAYS = 30


def _stats(db: Session, ids: list[int] | None = None) -> dict[int, tuple[int, datetime | None]]:
    """Per entry: page *events* in the last :data:`COUNT_DAYS` (tests out, twins once), and the last page."""
    since = datetime.now(UTC) - timedelta(days=COUNT_DAYS)
    stmt = (
        select(
            CallPage.entry_id,
            func.count(func.distinct(CallPage.event_id)).filter(
                CallPage.page_at >= since, CallPage.is_test.is_(False)
            ),
            func.max(CallPage.page_at),
        )
        .join(Call, Call.id == CallPage.call_id)
        # another recorder's copy of the transmission is counted on its primary
        .where(CallPage.entry_id.is_not(None), Call.duplicate_of.is_(None))
        .group_by(CallPage.entry_id)
    )
    if ids is not None:
        stmt = stmt.where(CallPage.entry_id.in_(ids))
    return {int(entry_id): (int(count or 0), last) for entry_id, count, last in db.execute(stmt)}


def _entries_out(db: Session, rows: list[TonePlanEntry]) -> list[TonePlanEntryOut]:
    """The rows with their scope's names and their counts — three queries for any number."""
    stats = _stats(db, [row.id for row in rows])
    system_ids = {row.system_id for row in rows if row.system_id}
    talkgroup_ids = {row.talkgroup_id for row in rows if row.talkgroup_id}
    systems = {s.id: s for s in db.scalars(select(System).where(System.id.in_(system_ids)))}
    talkgroups = {t.id: t for t in db.scalars(select(Talkgroup).where(Talkgroup.id.in_(talkgroup_ids)))}
    out = []
    for row in rows:
        count, last = stats.get(row.id, (0, None))
        system = systems.get(row.system_id) if row.system_id else None
        talkgroup = talkgroups.get(row.talkgroup_id) if row.talkgroup_id else None
        out.append(
            TonePlanEntryOut(
                id=row.id,
                label=row.label,
                kind=row.kind,
                a_hz=row.a_hz,
                b_hz=row.b_hz,
                tolerance_hz=row.tolerance_hz,
                system_id=row.system_id,
                system_name=system.name if system else None,
                talkgroup_id=row.talkgroup_id,
                tgid=talkgroup.tgid if talkgroup else None,
                talkgroup_alias=talkgroup.alias if talkgroup else None,
                role=row.role,
                enabled=row.enabled,
                notes=row.notes,
                source=row.source,
                pages_30d=count,
                last_paged_at=last,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
        )
    return out


def _one(db: Session, row: TonePlanEntry) -> TonePlanEntryOut:
    return _entries_out(db, [row])[0]


def _validate(db: Session, row: TonePlanEntry) -> None:
    if row.kind == "single":
        row.b_hz = None
    elif row.b_hz is None:
        raise HTTPException(status_code=422, detail=f"b_hz: a {row.kind} entry needs two tones")
    elif row.kind == "warble" and row.a_hz > row.b_hz:
        row.a_hz, row.b_hz = row.b_hz, row.a_hz  # unordered: stored low then high
    if row.kind == "two_tone" and row.b_hz is not None and abs(row.a_hz - row.b_hz) < 1:
        raise HTTPException(status_code=422, detail="a_hz and b_hz are the same tone")
    if row.system_id is not None and db.get(System, row.system_id) is None:
        raise HTTPException(status_code=422, detail=f"system_id: no system {row.system_id}")
    if row.talkgroup_id is not None:
        talkgroup = db.get(Talkgroup, row.talkgroup_id)
        if talkgroup is None:
            raise HTTPException(status_code=422, detail=f"talkgroup_id: no talkgroup {row.talkgroup_id}")
        if row.system_id is None:
            row.system_id = talkgroup.system_id
        elif talkgroup.system_id != row.system_id:
            raise HTTPException(status_code=422, detail="talkgroup_id is on another system")
    if not (row.label or "").strip():
        raise HTTPException(status_code=422, detail="label is required")
    row.label = row.label.strip()


#: Fields a ``PATCH`` may set back to null (clearing a scope, a note, the B tone of a
#: single); every other field ignores an explicit null.
_NULLABLE = frozenset({"b_hz", "system_id", "talkgroup_id", "notes"})


def _apply(row: TonePlanEntry, fields: dict[str, Any]) -> None:
    for key in (
        "label", "kind", "a_hz", "b_hz", "tolerance_hz", "system_id", "talkgroup_id",
        "role", "notes", "source",
    ):  # fmt: skip
        if key in fields and (fields[key] is not None or key in _NULLABLE):
            setattr(row, key, fields[key])
    if fields.get("enabled") is not None:
        row.enabled = bool(fields["enabled"])


@router.get(
    "",
    response_model=list[TonePlanEntryOut],
    summary="The tone plan",
    description=(
        "Every tone-plan entry — which tones mean which department (or all-call tone) was "
        "paged — with how many page events each matched in the last 30 days (tests excluded, "
        "a page heard on two channels counted once). Ordered by label. `notes` and `source` "
        "are the operator's own bookkeeping and come back null unless the caller is an admin."
    ),
)
def list_entries(db: DbSession, principal: OptionalPrincipal) -> list[TonePlanEntryOut]:
    rows = list(db.scalars(select(TonePlanEntry).order_by(TonePlanEntry.label, TonePlanEntry.id)))
    out = _entries_out(db, rows)
    if principal is None or not principal.is_admin:
        out = [entry.model_copy(update={"notes": None, "source": None}) for entry in out]
    return out


@router.post(
    "",
    response_model=TonePlanEntryOut,
    status_code=201,
    summary="Add a tone-plan entry (admin)",
    description=(
        "`two_tone` is an ordered A/B pair, `warble` two tones alternating in either order, "
        "`single` one long tone (no `b_hz`). `tolerance_hz` defaults to 15. Calls already "
        "stored are not re-read until `POST /api/tone-plan/rematch` (or `keyup pages rematch`)."
    ),
)
def create_entry(body: TonePlanEntryIn, db: DbSession, principal: AdminPrincipal) -> TonePlanEntryOut:  # noqa: ARG001
    fields = body.model_dump(exclude_unset=True)
    if not fields.get("label") or fields.get("a_hz") is None:
        raise HTTPException(status_code=422, detail="label and a_hz are required")
    row = TonePlanEntry(kind="two_tone", tolerance_hz=15.0, role="department", enabled=True, source="manual")
    _apply(row, fields)
    _validate(db, row)
    db.add(row)
    db.commit()
    return _one(db, row)


@router.patch(
    "/{entry_id}",
    response_model=TonePlanEntryOut,
    summary="Edit a tone-plan entry (admin)",
    responses={404: {"description": "No such entry"}},
)
def patch_entry(
    entry_id: int, body: TonePlanEntryIn, db: DbSession, principal: AdminPrincipal  # noqa: ARG001
) -> TonePlanEntryOut:
    row = db.get(TonePlanEntry, entry_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no tone-plan entry {entry_id}")
    _apply(row, body.model_dump(exclude_unset=True))
    _validate(db, row)
    db.commit()
    return _one(db, row)


@router.delete(
    "/{entry_id}",
    status_code=204,
    summary="Delete a tone-plan entry (admin)",
    description="The calls it matched keep their page rows, now unnamed, until the next re-match.",
    responses={404: {"description": "No such entry"}},
)
def delete_entry(entry_id: int, db: DbSession, principal: AdminPrincipal) -> Response:  # noqa: ARG001
    row = db.get(TonePlanEntry, entry_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no tone-plan entry {entry_id}")
    db.delete(row)
    db.commit()
    return Response(status_code=204)


@router.post(
    "/rematch",
    response_model=ToneRematchOut,
    summary="Re-match recent calls against the tone plan (admin)",
    description=(
        "Re-runs the matcher over every toned call of the last `days` (default 30, at most 31) "
        "from the tones stored on it — no audio is read, and no alert fires. One rematch runs "
        "at a time: a second request while one is going is refused with 409. For a longer "
        "range use `keyup pages rematch --since`."
    ),
    responses={409: {"description": "Another rematch is running"}},
)
def rematch(body: ToneRematchIn, db: DbSession, principal: AdminPrincipal) -> ToneRematchOut:  # noqa: ARG001
    try:
        stats = page_service.rematch(
            db,
            effective_settings(db),
            since=datetime.now(UTC) - timedelta(days=body.days),
            system_ids=[body.system_id] if body.system_id else None,
        )
    except page_service.RematchBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return ToneRematchOut(**stats)


@router.get(
    "/suggestions",
    response_model=list[ToneSuggestionOut],
    summary="Suggested entries from transcripts (admin)",
    description=(
        "Two-tone pairs no enabled entry names, heard at least `min_count` times in the last "
        "`days`, each with the unit the dispatcher most often named right after the tones "
        "(the first phrase ending in Fire, FD, Ambulance, EMS, Rescue or Department) and that "
        "name's share among the transcripts that named one. Low-confidence suggestions are "
        "listed too; sorted by how often the pair was heard."
    ),
)
def suggestions(
    db: DbSession,
    principal: AdminPrincipal,  # noqa: ARG001
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    min_count: Annotated[int, Query(ge=1, le=1000)] = 5,
) -> list[ToneSuggestionOut]:
    return [
        ToneSuggestionOut(**suggestion.__dict__)
        for suggestion in page_service.suggest(db, days=days, min_count=min_count)
    ]


@router.post(
    "/suggestions/accept",
    response_model=TonePlanEntryOut,
    status_code=201,
    summary="Accept a suggestion as a tone-plan entry (admin)",
    description=(
        "Creates a `two_tone` entry with `source='suggested'` and re-matches the calls that "
        "carried an unnamed pair within its tolerance, so they read the new label at once."
    ),
)
def accept_suggestion(
    body: ToneSuggestionAccept, db: DbSession, principal: AdminPrincipal  # noqa: ARG001
) -> TonePlanEntryOut:
    row = TonePlanEntry(
        label=body.label,
        kind="two_tone",
        a_hz=body.a_hz,
        b_hz=body.b_hz,
        tolerance_hz=body.tolerance_hz,
        role=body.role,
        system_id=body.system_id,
        talkgroup_id=body.talkgroup_id,
        enabled=True,
        source="suggested",
    )
    _validate(db, row)
    db.add(row)
    db.commit()
    tol = row.tolerance_hz
    call_ids = list(
        db.scalars(
            select(CallPage.call_id)
            .where(
                CallPage.entry_id.is_(None),
                CallPage.kind == "two_tone",
                CallPage.a_hz.between(row.a_hz - tol, row.a_hz + tol),
                CallPage.b_hz.between((row.b_hz or 0) - tol, (row.b_hz or 0) + tol),
            )
            .distinct()
        )
    )
    if call_ids:
        # The entry is saved either way; a pass already running (or the next one) relabels them.
        with suppress(page_service.RematchBusy):
            page_service.rematch(db, effective_settings(db), call_ids=call_ids)
    return _one(db, db.get(TonePlanEntry, row.id))
