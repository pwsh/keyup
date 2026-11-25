"""Where radios were heard: ``GET /radios/{id}/sightings`` and ``GET /sites/{id}/roamers`` (P5).

Both read ``radio_sightings`` — the rolling rows :mod:`app.services.sighting_fold` derives
from calls and control-channel events, plus the rows an imported list reported — and both
are **staff-only under every guest policy**: which site a radio was at, and when, is
presence data about the person carrying it, so a guest is answered 401 even where the
radio directory itself is public (P6).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import models
from app.auth import RequiredPrincipal
from app.db import get_session
from app.models import Radio, RadioSighting, Site, System, Talkgroup
from app.schemas import RadioSightingOut, SiteRoamerGroupOut, SiteRoamerOut, SiteRoamersOut
from app.services.sightings import HEARD_SOURCES

router = APIRouter(tags=["directory"])
DbSession = Annotated[Session, Depends(get_session)]

__all__ = ["router"]


def _batch_origins(db: Session, ids: set[int]) -> dict[int, str]:
    """``{batch id: origin}`` for the import batches named, when import batches are recorded.

    The batch table belongs to the radio-list importer; until it exists in this tree there
    is nothing to look up, and an import row is shown with its batch id alone.  ``origin``
    is the free-text "where this list came from"; the file name stands in where it is blank.
    """
    batch = getattr(models, "RadioImportBatch", None)
    if batch is None or not ids:
        return {}
    columns = [getattr(batch, name) for name in ("origin", "filename") if hasattr(batch, name)]
    if not columns:
        return {}
    out: dict[int, str] = {}
    for batch_id, *values in db.execute(select(batch.id, *columns).where(batch.id.in_(sorted(ids)))):
        label = next((value for value in values if value), None)
        if label:
            out[int(batch_id)] = str(label)
    return out


@router.get(
    "/radios/{radio_id}/sightings",
    response_model=list[RadioSightingOut],
    summary="Where a radio was heard",
    description=(
        "One row per site and source, newest first: `call` and `event` rows are calls and "
        "control-channel messages the archive heard, with the site, the talkgroup of the newest "
        "one, when it was first and last heard there and how many times; an `import` row is an "
        "imported list's report that the radio was at a site — *not heard here* — with the batch "
        "that reported it. Signed-in readers only, under every guest policy."
    ),
)
def radio_sightings(
    radio_id: int,
    db: DbSession,
    principal: RequiredPrincipal,  # noqa: ARG001 - the dependency is the guard
    limit: Annotated[int, Query(ge=1, le=1000, description="Most rows to return")] = 200,
) -> list[RadioSightingOut]:
    radio = db.get(Radio, radio_id)
    if radio is None:
        raise HTTPException(status_code=404, detail=f"no radio {radio_id}")
    rows = db.execute(
        select(RadioSighting, Site.name, Site.system_id, System.name)
        .outerjoin(Site, Site.id == RadioSighting.site_id)
        .outerjoin(System, System.id == Site.system_id)
        .where(RadioSighting.radio_pk == radio_id)
        .order_by(RadioSighting.last_at.desc().nulls_last(), RadioSighting.id)
        .limit(limit)
    ).all()
    tgids = {row[0].tgid for row in rows if row[0].tgid is not None}
    talkgroups = (
        {
            tgid: (pk, alias)
            for pk, tgid, alias in db.execute(
                select(Talkgroup.id, Talkgroup.tgid, Talkgroup.alias).where(
                    Talkgroup.system_id == radio.system_id, Talkgroup.tgid.in_(sorted(tgids))
                )
            )
        }
        if tgids
        else {}
    )
    origins = _batch_origins(db, {row[0].batch_id for row in rows if row[0].batch_id is not None})
    out: list[RadioSightingOut] = []
    for sighting, site_name, system_id, system_name in rows:
        talkgroup = talkgroups.get(sighting.tgid) if sighting.tgid is not None else None
        out.append(
            RadioSightingOut(
                id=sighting.id,
                source=sighting.source,
                heard=sighting.source in HEARD_SOURCES,
                site_id=sighting.site_id,
                site_name=site_name,
                system_id=system_id,
                system_name=system_name,
                site_text=sighting.site_text,
                tgid=sighting.tgid,
                talkgroup_id=talkgroup[0] if talkgroup else None,
                talkgroup_alias=talkgroup[1] if talkgroup else None,
                system_p25=sighting.system_p25,
                wacn=sighting.wacn,
                nac=sighting.nac,
                control_frequency_hz=sighting.control_frequency_hz,
                first_at=sighting.first_at,
                last_at=sighting.last_at,
                count=sighting.count,
                batch_id=sighting.batch_id,
                origin=origins.get(sighting.batch_id) if sighting.batch_id is not None else None,
            )
        )
    return out


RoamerKind = Literal["home", "local", "roaming"]


def _kind(wacn: int, home: int, system: System) -> RoamerKind:
    """Where a radio's id says it is homed, relative to the site's own system.

    ``local``: heard only in the plain form (home system 0), so the air never said.
    ``home``: the site's own P25 system id — and WACN, where both sides know one.
    ``roaming``: anything else, including every fully qualified id on a system whose own
    P25 system id keyup does not know.
    """
    if not home:
        return "local"
    same_system = system.system_id is not None and home == system.system_id
    same_wacn = not wacn or system.wacn is None or wacn == system.wacn
    return "home" if same_system and same_wacn else "roaming"


@router.get(
    "/sites/{site_id}/roamers",
    response_model=SiteRoamersOut,
    summary="Radios from other systems heard at a site",
    description=(
        "Every radio heard at the site (calls and control-channel events) in the last `days`, "
        "counted by the home system its id carries: `home` (the site's own system), `local` "
        "(heard only in the plain form, home unknown) and `roaming` (homed elsewhere), with the "
        "roaming radios listed, most recent first. Imported lists' reports are not counted: "
        "nobody here heard them. Signed-in readers only, under every guest policy."
    ),
)
def site_roamers(
    site_id: int,
    db: DbSession,
    principal: RequiredPrincipal,  # noqa: ARG001 - the dependency is the guard
    days: Annotated[int, Query(ge=1, le=3650, description="How far back to look")] = 30,
    limit: Annotated[int, Query(ge=0, le=500, description="Most roaming radios to list")] = 50,
) -> SiteRoamersOut:
    site = db.get(Site, site_id)
    if site is None:
        raise HTTPException(status_code=404, detail=f"no site {site_id}")
    system = db.get(System, site.system_id)
    assert system is not None  # noqa: S101 - sites.system_id is NOT NULL with a foreign key
    cutoff = datetime.now(UTC) - timedelta(days=days)
    rows = db.execute(
        select(
            Radio.id,
            Radio.radio_id,
            Radio.unit_id,
            Radio.alias,
            Radio.wacn,
            Radio.home_system_id,
            RadioSighting.count,
            RadioSighting.first_at,
            RadioSighting.last_at,
            RadioSighting.tgid,
        )
        .join(Radio, Radio.id == RadioSighting.radio_pk)
        .where(
            RadioSighting.site_id == site_id,
            RadioSighting.source.in_(sorted(HEARD_SOURCES)),
            RadioSighting.last_at >= cutoff,
        )
    ).all()

    # A radio heard both talking and on the control channel has a row for each: one radio.
    radios: dict[int, dict[str, Any]] = {}
    for pk, number, unit_id, alias, wacn, home, count, first_at, last_at, tgid in rows:
        entry = radios.setdefault(
            pk,
            {
                "radio_id": number,
                "label": unit_id or alias,
                "wacn": wacn,
                "home": home,
                "count": 0,
                "first_at": first_at,
                "last_at": last_at,
                "tgid": tgid,
            },
        )
        entry["count"] += int(count)
        if first_at is not None and (entry["first_at"] is None or first_at < entry["first_at"]):
            entry["first_at"] = first_at
        if last_at is not None and (entry["last_at"] is None or last_at > entry["last_at"]):
            entry["last_at"] = last_at
            entry["tgid"] = tgid if tgid is not None else entry["tgid"]

    names: dict[tuple[int, int | None], str] = {
        (p25, wacn): name
        for p25, wacn, name in db.execute(
            select(System.system_id, System.wacn, System.name).where(System.system_id.is_not(None))
        )
    }

    def home_name(wacn: int, home: int) -> str | None:
        if not home:
            return None
        exact = names.get((home, wacn or None))
        if exact:
            return exact
        return next((name for (p25, _), name in sorted(names.items()) if p25 == home), None)

    groups: dict[tuple[int, int], dict[str, Any]] = {}
    tally = {"home": 0, "local": 0, "roaming": 0}
    roamers: list[SiteRoamerOut] = []
    for pk, entry in radios.items():
        kind = _kind(entry["wacn"], entry["home"], system)
        tally[kind] += 1
        key = (entry["wacn"], entry["home"]) if kind != "local" else (0, 0)
        group = groups.setdefault(key, {"kind": kind, "radios": 0, "sightings": 0, "last_at": None})
        group["radios"] += 1
        group["sightings"] += entry["count"]
        if entry["last_at"] is not None and (group["last_at"] is None or entry["last_at"] > group["last_at"]):
            group["last_at"] = entry["last_at"]
        if kind == "roaming":
            roamers.append(
                SiteRoamerOut(
                    radio_pk=pk,
                    radio_id=entry["radio_id"],
                    label=entry["label"],
                    wacn=entry["wacn"] or None,
                    home_system_id=entry["home"],
                    home_system_name=home_name(entry["wacn"], entry["home"]),
                    tgid=entry["tgid"],
                    count=entry["count"],
                    first_at=entry["first_at"],
                    last_at=entry["last_at"],
                )
            )
    epoch = datetime.min.replace(tzinfo=UTC)
    roamers.sort(key=lambda row: (row.last_at or epoch, row.radio_pk), reverse=True)
    order = {"home": 0, "roaming": 1, "local": 2}
    return SiteRoamersOut(
        site_id=site.id,
        site_name=site.name,
        system_id=system.id,
        system_name=system.name,
        system_p25=system.system_id,
        days=days,
        radios=len(radios),
        home=tally["home"],
        local=tally["local"],
        roaming=tally["roaming"],
        groups=[
            SiteRoamerGroupOut(
                wacn=wacn or None,
                home_system_id=home or None,
                home_system_name=home_name(wacn, home),
                kind=group["kind"],
                radios=group["radios"],
                sightings=group["sightings"],
                last_at=group["last_at"],
            )
            for (wacn, home), group in sorted(
                groups.items(), key=lambda item: (order[item[1]["kind"]], -item[1]["radios"], item[0])
            )
        ],
        roamers=roamers[:limit],
    )
