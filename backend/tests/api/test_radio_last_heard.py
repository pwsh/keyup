"""``radios.last_site_id`` / ``last_tgid`` from control-channel events, and guest exposure (P5).

Events move the two columns in the presence touch they already issue: newest event wins,
a denied request does not name the talkgroup, an event without one keeps the stored value.
Nothing here is sent to a guest: the columns are staff-only — ``RadioOut`` carries them
for a signed-in reader (the Radios page's "Last site"), and
:func:`app.services.visibility.guest_radio_out` nulls them for a guest under every policy.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from app.models import Call, Radio, Site
from app.schemas import RadioDetail, RadioOut
from tests.api.conftest import Archive, bearer
from tests.conftest import requires_db

pytestmark = requires_db

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
SYSTEM = {"label": "Example System", "wacn": 101010, "system_id": 52, "nac": 52}
NORTH = {"label": "North", "rfss": 10, "site": 1, "lra": 10}
SOUTH = {"label": "South", "rfss": 10, "site": 2, "lra": 10}
RADIO = 5_201_777
STAFF_ONLY = ("last_site_id", "last_tgid")


@pytest.fixture
def upload_token(session) -> str:  # noqa: ANN001
    from app.auth import create_api_token

    _, raw = create_api_token(session, "tests-recorder", ["upload"], created_by="tests")
    return raw


def push(client, token: str, site: dict, *events: dict) -> dict:  # noqa: ANN001
    document = {"recorder": "trunkd", "system": SYSTEM, "site": site, "events": list(events)}
    response = client.post("/api/recorder/events", json=document, headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


def event(at: datetime, **overrides: Any) -> dict:
    base = {
        "at": at.isoformat(),
        "kind": "unit_registration",
        "opcode": 44,
        "radio_id": RADIO,
        "result": "accept",
    }
    return base | overrides


def last(session) -> tuple:  # noqa: ANN001
    session.expire_all()
    radio = session.scalars(select(Radio).where(Radio.radio_id == RADIO)).one()
    return radio.last_site_id, radio.last_tgid


def site_id(session, name: str) -> int:  # noqa: ANN001
    return session.scalars(select(Site.id).where(Site.name == name)).one()


def test_events_set_the_last_site_and_talkgroup_newest_first(client, session, upload_token) -> None:  # noqa: ANN001
    push(
        client,
        upload_token,
        NORTH,
        event(NOW),
        event(NOW + timedelta(seconds=2), kind="group_affiliation", opcode=40, talkgroup=1101),
    )
    north = site_id(session, "North")
    assert last(session) == (north, 1101)

    # A denied affiliation, later, at another site: the site moves, the talkgroup does not.
    push(
        client,
        upload_token,
        SOUTH,
        event(NOW + timedelta(minutes=5), kind="group_affiliation", opcode=40, talkgroup=1999, result="deny"),
    )
    south = site_id(session, "South")
    assert last(session) == (south, 1101)

    # A spooled backlog from North, older than what is stored, changes nothing.
    push(
        client,
        upload_token,
        NORTH,
        event(NOW + timedelta(minutes=1), kind="group_affiliation", opcode=40, talkgroup=1202),
    )
    assert last(session) == (south, 1101)

    # A newer registration (no talkgroup) moves the site and keeps the talkgroup.
    push(client, upload_token, NORTH, event(NOW + timedelta(minutes=9)))
    assert last(session) == (north, 1101)


# ---- guests never see them -----------------------------------------------------------


def _shown(value: Any) -> set[str]:
    """Every staff-only key anywhere in the document that carries a value."""
    if isinstance(value, dict):
        own = {key for key in STAFF_ONLY if value.get(key) is not None}
        return own | {key for item in value.values() for key in _shown(item)}
    if isinstance(value, list):
        return {key for item in value for key in _shown(item)}
    return set()


def test_the_columns_are_staff_fields_wherever_a_radio_schema_carries_them() -> None:
    from app.services.visibility import STAFF_RADIO_FIELDS

    for schema in (RadioOut, RadioDetail):
        assert set(STAFF_ONLY) <= set(schema.model_fields), schema.__name__
    assert set(STAFF_ONLY) <= set(STAFF_RADIO_FIELDS)


def test_a_guest_is_never_sent_the_last_site_or_talkgroup(client, session, archive: Archive) -> None:  # noqa: ANN001
    call = session.get(Call, archive.transcribed_id)
    # Ingest has already filled them; make sure every radio has a value a leak would show.
    site = session.scalars(select(Site.id)).first()
    session.execute(update(Radio).values(last_site_id=site, last_tgid=4242))
    session.commit()

    radio_pk = call.radio_id
    for path in ("/api/radios", f"/api/radios/{radio_pk}", "/api/calls", f"/api/calls/{call.id}"):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)
        assert not _shown(response.json()), path
    # Signed in, the radio page carries them.
    from app.auth import create_api_token  # noqa: PLC0415

    _, raw = create_api_token(session, "tests-reader", ["read"], created_by="tests")
    detail = client.get(f"/api/radios/{radio_pk}", headers=bearer(raw)).json()
    assert (detail["last_site_id"], detail["last_tgid"]) == (site, 4242)
