"""Radio alias provenance through the API and the importers (P1).

``PATCH /radios/{id}`` sets ``manual``; ``GET /radios?alias_source=``; the candidates
endpoints; the playlist importer through the alias rule; ingest marking what it filled as
``recorder``.  Aliases are synthetic (``UNIT_A1`` and friends).
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import ActivityEvent, Call, Radio, RadioAliasCandidate
from app.services.alias import apply_alias
from tests.api.conftest import Archive, bearer
from tests.conftest import requires_db

pytestmark = requires_db


def target_radio(session: Session, archive: Archive) -> Radio:
    return session.get(Radio, session.get(Call, archive.transcribed_id).radio_id)


def candidates(session: Session, radio_pk: int) -> set[tuple[str, str]]:
    session.expire_all()
    rows = session.scalars(select(RadioAliasCandidate).where(RadioAliasCandidate.radio_pk == radio_pk))
    return {(row.source, row.value) for row in rows}


def playlist(radio_number: int, name: str) -> str:
    return f"""<?xml version="1.0"?>
    <playlist xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
      <alias name="{name}">
        <id xsi:type="radio" value="{radio_number}" protocol="APCO25"/>
      </alias>
    </playlist>"""


# ---- ingest -----------------------------------------------------------------------------


def test_ingest_marks_a_filled_alias_as_recorder_and_never_moves_it_afterwards(
    session: Session, archive: Archive
) -> None:
    from app.ingest.service import upsert_radio

    radio = target_radio(session, archive)
    radio.alias = radio.alias_source = radio.alias_confidence = None
    session.commit()
    seen = datetime(2026, 11, 2, tzinfo=UTC)
    key = {"radio_id": radio.radio_id, "wacn": radio.wacn, "home_system": radio.home_system_id}
    upsert_radio(session, radio.system_id, seen_at=seen, alias="TAG_A1", **key)
    session.commit()
    session.refresh(radio)
    assert (radio.alias, radio.alias_source, radio.alias_confidence) == ("TAG_A1", "recorder", "unknown")
    assert radio.alias_updated_at == seen

    # A manual alias stays, with its provenance, whatever the recorder sends next.
    apply_alias(session, radio, "UNIT_A1", source="manual")
    session.commit()
    upsert_radio(session, radio.system_id, seen_at=seen, alias="TAG_B2", **key)
    session.commit()
    session.refresh(radio)
    assert (radio.alias, radio.alias_source, radio.alias_confidence) == ("UNIT_A1", "manual", "full")

    # A brand-new radio carries the provenance from its insert.
    pk = upsert_radio(session, radio.system_id, seen_at=seen, alias="TAG_C3", radio_id=9299901, wacn=0, home_system=0)
    upsert_radio(session, radio.system_id, seen_at=seen, radio_id=9299902, wacn=0, home_system=0)
    session.commit()
    fresh = session.get(Radio, pk)
    assert (fresh.alias, fresh.alias_source) == ("TAG_C3", "recorder")
    silent = session.scalars(select(Radio).where(Radio.radio_id == 9299902)).one()
    assert (silent.alias, silent.alias_source, silent.alias_updated_at) == (None, None, None)


# ---- PATCH, filter, candidates ----------------------------------------------------------


def test_patch_sets_manual_audits_it_and_null_clears_the_source(
    client: TestClient, session: Session, archive: Archive, write_token: str
) -> None:
    radio = target_radio(session, archive)
    radio.alias, radio.alias_source, radio.alias_confidence = "UNIT_A1", "import", "head7"
    session.commit()

    body = client.patch(f"/api/radios/{radio.id}", json={"alias": "UNIT_A1 ENGINE"}, headers=bearer(write_token)).json()
    assert (body["alias"], body["alias_source"], body["alias_confidence"]) == ("UNIT_A1 ENGINE", "manual", "full")
    assert body["alias_updated_at"] is not None
    event = session.scalars(select(ActivityEvent).where(ActivityEvent.kind == "radio.alias_changed")).one()
    assert event.meta["old"] == "UNIT_A1"
    assert event.meta["old_source"] == "import"
    assert event.meta["new"] == "UNIT_A1 ENGINE"
    assert event.meta["source"] == "manual"
    assert event.meta["by"] == "token:tests-write"
    assert ("manual", "UNIT_A1 ENGINE") in candidates(session, radio.id)

    # Other fields in the same PATCH still land; an unchanged alias is no new audit row.
    body = client.patch(
        f"/api/radios/{radio.id}", json={"alias": "UNIT_A1 ENGINE", "notes": "n"}, headers=bearer(write_token)
    ).json()
    assert body["notes"] == "n"
    assert len(list(session.scalars(select(ActivityEvent).where(ActivityEvent.kind == "radio.alias_changed")))) == 1

    cleared = client.patch(f"/api/radios/{radio.id}", json={"alias": None}, headers=bearer(write_token)).json()
    assert (cleared["alias"], cleared["alias_source"], cleared["alias_confidence"]) == (None, None, None)
    # Cleared, automation may fill it again.
    session.expire_all()
    radio = session.get(Radio, radio.id)
    assert apply_alias(session, radio, "TAG_A1", source="recorder").outcome == "applied"


def test_list_filters_by_alias_source(
    client: TestClient, session: Session, archive: Archive, read_token: str
) -> None:
    radio = target_radio(session, archive)
    radio.alias, radio.alias_source = "UNIT_A1", "manual"
    session.commit()
    headers = bearer(read_token)

    manual = client.get("/api/radios", params={"alias_source": "manual"}, headers=headers).json()
    assert [row["id"] for row in manual["items"]] == [radio.id]
    either = client.get("/api/radios", params=[("alias_source", "manual"), ("alias_source", "none")], headers=headers).json()
    unset = client.get("/api/radios", params={"alias_source": "none"}, headers=headers).json()
    assert either["total"] == unset["total"] + 1
    assert radio.id not in {row["id"] for row in unset["items"]}
    assert client.get("/api/radios", params={"alias_source": "bogus"}, headers=headers).status_code == 422
    # Provenance is staff-only, so the filter is too (the suite runs guests under ``public``).
    assert client.get("/api/radios", params={"alias_source": "manual"}).status_code == 401


def test_candidates_endpoint_and_accept(
    client: TestClient, session: Session, archive: Archive, read_token: str, write_token: str
) -> None:
    radio = target_radio(session, archive)
    radio.alias, radio.alias_source = "UNIT_A1", "talker"
    session.commit()
    # A lower-ranked import is kept as a candidate only.
    decision = apply_alias(session, radio, "UNIT_B2", source="import", at=datetime(2026, 11, 3, tzinfo=UTC))
    session.commit()
    assert (decision.outcome, decision.reason) == ("candidate_only", "lower_rank")
    assert session.get(Radio, radio.id).alias == "UNIT_A1"

    assert client.get(f"/api/radios/{radio.id}/aliases").status_code == 401
    listed = client.get(f"/api/radios/{radio.id}/aliases", headers=bearer(read_token)).json()
    assert [(row["source"], row["value"], row["sightings"]) for row in listed] == [("import", "UNIT_B2", 1)]
    assert client.get("/api/radios/999999/aliases", headers=bearer(read_token)).status_code == 404

    url = f"/api/radios/{radio.id}/aliases/accept"
    # Anonymous: refused (CSRF guard 403, or 401), never accepted.
    assert client.post(url, json={"value": "UNIT_B2"}).status_code in (401, 403)
    assert client.post(url, json={"value": "UNIT_B2"}, headers=bearer(read_token)).status_code == 403
    assert client.post(url, json={"value": "NOT_PROPOSED"}, headers=bearer(write_token)).status_code == 422
    body = client.post(url, json={"value": "UNIT_B2"}, headers=bearer(write_token)).json()
    assert (body["alias"], body["alias_source"]) == ("UNIT_B2", "manual")
    detail = client.get(f"/api/radios/{radio.id}", headers=bearer(read_token)).json()
    assert {(c["source"], c["value"]) for c in detail["alias_candidates"]} == {("import", "UNIT_B2"), ("manual", "UNIT_B2")}


def test_bulk_still_refuses_alias(client: TestClient, session: Session, archive: Archive, write_token: str) -> None:
    radio = target_radio(session, archive)
    result = client.post(
        "/api/radios/bulk", json={"ids": [radio.id], "changes": {"alias": "UNIT_A1"}}, headers=bearer(write_token)
    )
    assert result.status_code == 422


# ---- the playlist importer --------------------------------------------------------------


def test_playlist_import_keeps_a_manual_alias_and_reports_it(
    client: TestClient, session: Session, archive: Archive, write_token: str
) -> None:
    radio = target_radio(session, archive)
    apply_alias(session, radio, "UNIT_A1", source="manual")
    session.commit()

    result = client.post(
        "/api/radios/import",
        json={"content": playlist(radio.radio_id, "PLAYLIST_A1"), "format": "xml"},
        headers=bearer(write_token),
    )
    assert result.status_code == 200, result.text
    assert result.json()["kept_manual"] == 1
    assert result.json()["updated"] == 0
    session.expire_all()
    radio = session.get(Radio, radio.id)
    assert (radio.alias, radio.alias_source) == ("UNIT_A1", "manual")
    assert ("playlist", "PLAYLIST_A1") in candidates(session, radio.id)


def test_playlist_import_replaces_a_recorder_alias_but_not_an_on_air_one(
    client: TestClient, session: Session, archive: Archive, write_token: str
) -> None:
    radio = target_radio(session, archive)
    radio.alias, radio.alias_source = "TAG_A1", "recorder"
    session.commit()
    content = playlist(radio.radio_id, "PLAYLIST_A1")
    result = client.post("/api/radios/import", json={"content": content, "format": "xml"}, headers=bearer(write_token))
    assert result.json()["updated"] == 1
    session.expire_all()
    radio = session.get(Radio, radio.id)
    assert (radio.alias, radio.alias_source, radio.alias_confidence) == ("PLAYLIST_A1", "playlist", "unknown")

    radio.alias, radio.alias_source = "TALKER_A1", "talker"
    session.commit()
    result = client.post("/api/radios/import", json={"content": content, "format": "xml"}, headers=bearer(write_token))
    assert (result.json()["updated"], result.json()["kept_manual"]) == (0, 0)
    session.expire_all()
    assert session.get(Radio, radio.id).alias == "TALKER_A1"


def test_playlist_import_never_creates_an_unheard_radio(session: Session, archive: Archive) -> None:
    """A radio id keyup has never heard is counted and skipped, never created — the same
    rule the radio-list import keeps (docs/RADIO_IMPORT.md, "Never creates radios")."""
    from app.ingest.playlist_import import AliasEntry, import_entries

    system_id = session.scalars(select(Radio.system_id)).first()
    before = session.scalar(select(func.count()).select_from(Radio))
    summary = import_entries(
        session,
        [
            AliasEntry(name="PLAYLIST_Z9", radio_ids=[9299911, 9299912]),
            AliasEntry(name="PLAYLIST_Z9B", radio_ids=[9299911]),  # same unheard id twice: one count
        ],
        system_id=system_id,
    )
    session.commit()
    assert (summary.radios_not_heard, summary.radios_updated) == (2, 0)
    assert not hasattr(summary, "radios_created")
    assert session.scalars(select(Radio).where(Radio.radio_id.in_([9299911, 9299912]))).all() == []
    assert session.scalar(select(func.count()).select_from(Radio)) == before


def test_playlist_import_api_reports_unheard_radios(
    client: TestClient, session: Session, archive: Archive, write_token: str
) -> None:
    radio = target_radio(session, archive)
    content = (
        '<playlist version="4" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f'<alias name="PLAYLIST_A1"><id xsi:type="radio" value="{radio.radio_id}" protocol="APCO25"/></alias>'
        '<alias name="PLAYLIST_Z9"><id xsi:type="radio" value="9299911" protocol="APCO25"/></alias>'
        "</playlist>"
    )
    result = client.post("/api/radios/import", json={"content": content, "format": "xml"}, headers=bearer(write_token))
    assert result.status_code == 200, result.text
    body = result.json()
    assert (body["created"], body["radios_not_heard"]) == (0, 1)
    assert session.scalars(select(Radio).where(Radio.radio_id == 9299911)).all() == []


def test_playlist_import_empty_name_keeps_a_radios_alias(session: Session, archive: Archive) -> None:
    from app.ingest.playlist_import import AliasEntry, import_entries

    radio = target_radio(session, archive)
    apply_alias(session, radio, "PLAYLIST_Z9", source="playlist")
    session.commit()
    # An empty name no longer clears the alias.
    summary = import_entries(session, [AliasEntry(name="", radio_ids=[radio.radio_id])], system_id=radio.system_id)
    session.commit()
    session.refresh(radio)
    assert radio.alias == "PLAYLIST_Z9"
    assert summary.radios_kept >= 1
