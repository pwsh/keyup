"""``/api/tone-plan`` and the page fields on ``/api/calls`` (docs/TONE_PAGES.md).

CRUD is admin-only (a guest is refused, a write token 403); the list is readable.  The call list
carries ``pages`` and filters on ``paged`` / ``paged_entry``; the detail carries
``page_twins``.  Suggestions and their accept, and the re-match endpoint.  Fictional
departments and channels throughout.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AlertRule, CallPage
from app.services import pages as page_service
from tests.api.conftest import bearer
from tests.test_tone_pages import channel, toned_call, two_tone

URL = "/api/tone-plan"


def _entry(client: TestClient, token: str, **body) -> dict:  # noqa: ANN003
    body.setdefault("kind", "two_tone")
    response = client.post(URL, json=body, headers=bearer(token))
    assert response.status_code == 201, response.text
    return response.json()


def test_writes_are_admin_only_and_the_list_is_readable(
    client: TestClient, session: Session, admin_token: str, write_token: str
) -> None:
    body = {"label": "Riverbend FD", "kind": "two_tone", "a_hz": 620, "b_hz": 850}
    assert client.post(URL, json=body).status_code in (401, 403)
    assert client.post(URL, json=body, headers=bearer(write_token)).status_code == 403
    created = _entry(client, admin_token, **body)
    assert (created["tolerance_hz"], created["role"], created["source"], created["enabled"]) == (
        15.0, "department", "manual", True,
    )  # fmt: skip
    assert [e["label"] for e in client.get(URL).json()] == ["Riverbend FD"]
    assert client.get(f"{URL}/suggestions", headers=bearer(write_token)).status_code == 403
    assert client.post(f"{URL}/rematch", json={}, headers=bearer(write_token)).status_code == 403


def test_create_edit_validate_and_delete(client: TestClient, session: Session, admin_token: str) -> None:
    p25 = channel(session, "Example P25", 1101, "FIRE DISPATCH")
    session.commit()
    # a two-tone entry needs its B tone; a single drops one it was given
    assert client.post(URL, json={"label": "X", "a_hz": 620}, headers=bearer(admin_token)).status_code == 422
    single = _entry(client, admin_token, label="Long tone", kind="single", a_hz=995, b_hz=500, role="general")
    assert single["b_hz"] is None
    # a warble is stored low then high
    warble = _entry(client, admin_token, label="All-call", kind="warble", a_hz=880, b_hz=470)
    assert (warble["a_hz"], warble["b_hz"]) == (470.0, 880.0)
    # a talkgroup scope fills in its system
    scoped = _entry(client, admin_token, label="Station 7", a_hz=620, b_hz=750, talkgroup_id=p25.id)
    assert (scoped["system_id"], scoped["tgid"], scoped["talkgroup_alias"]) == (p25.system_id, 1101, "FIRE DISPATCH")
    bad = client.post(URL, json={"label": "Y", "a_hz": 620, "b_hz": 750, "talkgroup_id": 99999}, headers=bearer(admin_token))
    assert bad.status_code == 422

    patched = client.patch(
        f"{URL}/{scoped['id']}", json={"enabled": False, "talkgroup_id": None, "system_id": None, "notes": "n"},
        headers=bearer(admin_token),
    )  # fmt: skip
    assert patched.status_code == 200
    assert (patched.json()["enabled"], patched.json()["system_id"], patched.json()["notes"]) == (False, None, "n")
    assert client.patch(f"{URL}/99999", json={"enabled": True}, headers=bearer(admin_token)).status_code == 404
    assert client.delete(f"{URL}/{single['id']}", headers=bearer(admin_token)).status_code == 204
    assert client.delete(f"{URL}/{single['id']}", headers=bearer(admin_token)).status_code == 404


def test_calls_carry_pages_filter_on_them_and_the_detail_names_the_twin(
    client: TestClient, session: Session, admin_token: str
) -> None:
    riverbend = _entry(client, admin_token, label="Riverbend FD", a_hz=620, b_hz=850)
    station7 = _entry(client, admin_token, label="Station 7", a_hz=620, b_hz=750)
    p25 = channel(session, "Example P25", 1101, "FIRE DISPATCH")
    vhf = channel(session, "Example VHF", 1, "VHF FIRE PAGE")
    at = datetime.now(UTC) - timedelta(hours=1)
    from app.runtime_settings import effective_settings  # noqa: PLC0415

    settings = effective_settings(session)
    a = toned_call(session, p25, two_tone(0.5, 621, 849) + two_tone(4.9, 620, 752), started=at)
    page_service.record_pages(session, a, settings)
    b = toned_call(session, vhf, two_tone(0.5, 619, 851), started=at + timedelta(seconds=0.1))
    page_service.record_pages(session, b, settings)
    unnamed = toned_call(session, p25, two_tone(0.5, 700, 900), started=at + timedelta(minutes=5))
    page_service.record_pages(session, unnamed, settings)
    quiet = toned_call(session, p25, [], started=at + timedelta(minutes=6))
    session.commit()

    listed = {c["id"]: c for c in client.get("/api/calls").json()["items"]}
    assert [p["label"] for p in listed[a.id]["pages"]] == ["Riverbend FD", "Station 7"]
    assert listed[a.id]["pages"][0]["a_hz"] == 621.0
    assert [p["label"] for p in listed[unnamed.id]["pages"]] == [None]
    assert listed[quiet.id]["pages"] == []

    def ids(**params) -> set[int]:  # noqa: ANN003
        return {c["id"] for c in client.get("/api/calls", params=params).json()["items"]}

    assert ids(paged="true") == {a.id, b.id}
    assert ids(paged="false") == {unnamed.id, quiet.id}
    assert ids(paged_entry=station7["id"]) == {a.id}
    assert ids(paged_entry=[riverbend["id"], station7["id"]]) == {a.id, b.id}
    assert client.get("/api/calls", params={"paged_entry": 2**40}).status_code == 422

    detail = client.get(f"/api/calls/{b.id}").json()
    assert [(t["id"], t["system_name"], t["talkgroup_alias"]) for t in detail["page_twins"]] == [
        (a.id, "Example P25", "FIRE DISPATCH")
    ]
    assert client.get(f"/api/calls/{quiet.id}").json()["page_twins"] == []
    # the list counts page events: the twin pair is one Riverbend page
    counts = {e["label"]: e["pages_30d"] for e in client.get(URL).json()}
    assert counts == {"Riverbend FD": 1, "Station 7": 1}


def test_suggestions_accept_and_rematch(client: TestClient, session: Session, admin_token: str) -> None:
    from app.runtime_settings import effective_settings  # noqa: PLC0415

    p25 = channel(session, "Example P25", 1101, "FIRE DISPATCH")
    settings = effective_settings(session)
    base = datetime.now(UTC) - timedelta(days=1)
    calls = []
    for i in range(5):
        call = toned_call(
            session, p25, two_tone(0.5, 660 + i, 600 - i), started=base + timedelta(hours=i),
            text="Lakeside Fire, LFD 1, respond",
        )  # fmt: skip
        page_service.record_pages(session, call, settings)
        calls.append(call)
    session.commit()

    (suggestion,) = client.get(f"{URL}/suggestions", headers=bearer(admin_token)).json()
    assert (suggestion["label"], suggestion["n"], suggestion["confidence"]) == ("Lakeside Fire", 5, 1.0)
    accepted = client.post(
        f"{URL}/suggestions/accept",
        json={"label": suggestion["label"], "a_hz": suggestion["a_hz"], "b_hz": suggestion["b_hz"]},
        headers=bearer(admin_token),
    )
    assert accepted.status_code == 201
    assert (accepted.json()["source"], accepted.json()["pages_30d"]) == ("suggested", 5)
    session.expire_all()
    assert {r.entry_id for r in session.scalars(select(CallPage))} == {accepted.json()["id"]}
    assert client.get(f"{URL}/suggestions", headers=bearer(admin_token)).json() == []

    result = client.post(f"{URL}/rematch", json={"days": 7}, headers=bearer(admin_token))
    assert result.status_code == 200
    assert (result.json()["calls"], result.json()["matched"]) == (5, 5)


def test_a_page_rule_round_trips_through_the_alerts_api(client: TestClient, session: Session, admin_token: str) -> None:
    body = {
        "name": "Riverbend pages",
        "kind": "page",
        "filters": {"entry_ids": [1], "include_general": False, "skip_tests": True},
        "channels": ["ntfy"],
        "channel_config": {"ntfy": {"topic": "pages"}},
        "cooldown_s": 0,
    }
    created = client.post("/api/alerts", json=body, headers=bearer(admin_token))
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "page"
    assert session.scalars(select(AlertRule.kind)).all() == ["page"]


def test_notes_and_source_are_for_admins(
    client: TestClient, session: Session, admin_token: str, read_token: str
) -> None:
    _entry(client, admin_token, label="Riverbend FD", a_hz=620, b_hz=850, notes="pager group 4")
    for headers in ({}, bearer(read_token)):
        (entry,) = client.get(URL, headers=headers).json()
        assert (entry["label"], entry["notes"], entry["source"]) == ("Riverbend FD", None, None)
    (entry,) = client.get(URL, headers=bearer(admin_token)).json()
    assert (entry["notes"], entry["source"]) == ("pager group 4", "manual")


def test_the_rematch_endpoint_is_capped_and_single_flight(
    client: TestClient, session: Session, admin_token: str
) -> None:
    from sqlalchemy import func  # noqa: PLC0415

    from app.db import engine  # noqa: PLC0415

    assert client.post(f"{URL}/rematch", json={"days": 32}, headers=bearer(admin_token)).status_code == 422
    with engine.connect() as other:
        other.execute(select(func.pg_advisory_lock(page_service.PAGE_REMATCH_LOCK_CLASS, 0)))
        busy = client.post(f"{URL}/rematch", json={"days": 7}, headers=bearer(admin_token))
        other.execute(select(func.pg_advisory_unlock(page_service.PAGE_REMATCH_LOCK_CLASS, 0)))
    assert busy.status_code == 409
    assert client.post(f"{URL}/rematch", json={"days": 31}, headers=bearer(admin_token)).status_code == 200
