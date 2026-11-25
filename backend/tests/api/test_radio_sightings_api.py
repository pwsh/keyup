"""``GET /radios/{id}/sightings`` and ``GET /sites/{id}/roamers`` (P5, alias-T7).

Staff-only under every guest policy: a guest gets 401 even where the radio directory is
public.  A signed-in reader sees heard rows with their site and talkgroup, and import rows
marked as not heard here; the roamers card counts radios by the home system their id
carries.  Radio ids, aliases and site names are synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Radio, Site, System, Talkgroup
from app.services.sightings import upsert_sighting
from tests.api.conftest import bearer
from tests.api.test_guest_privacy import _set
from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def heard(session: Session) -> dict[str, int]:
    now = datetime.now(UTC)
    home = System(name="Home System", system_id=0x3A1, wacn=0xBEE00)
    away = System(name="Away System", system_id=0x3A2, wacn=0xBEE00)
    session.add_all([home, away])
    session.flush()
    site = Site(system_id=home.id, name="North")
    session.add(site)
    session.add(Talkgroup(system_id=home.id, tgid=1101, alias="TG ALPHA"))
    session.flush()
    resident = Radio(
        system_id=home.id, radio_id=9_400_001, wacn=0xBEE00, home_system_id=0x3A1, alias="UNIT_A1"
    )
    roamer = Radio(system_id=home.id, radio_id=9_400_002, wacn=0xBEE00, home_system_id=0x3A2, unit_id="E9")
    plain = Radio(system_id=home.id, radio_id=9_400_003)
    stale = Radio(system_id=home.id, radio_id=9_400_004, wacn=0xBEE00, home_system_id=0x3A2)
    session.add_all([resident, roamer, plain, stale])
    session.flush()
    upsert_sighting(
        session, resident.id, source="call", at=now - timedelta(hours=2), site_id=site.id, tgid=1101, count=4
    )
    upsert_sighting(session, resident.id, source="event", at=now - timedelta(hours=1), site_id=site.id)
    upsert_sighting(
        session, roamer.id, source="call", at=now - timedelta(minutes=5), site_id=site.id, tgid=1101
    )
    upsert_sighting(
        session, roamer.id, source="event", at=now - timedelta(minutes=9), site_id=site.id, count=2
    )
    upsert_sighting(session, plain.id, source="call", at=now - timedelta(days=1), site_id=site.id)
    upsert_sighting(session, stale.id, source="call", at=now - timedelta(days=90), site_id=site.id)
    # An outside list says the resident was somewhere else: reported, not heard.
    upsert_sighting(
        session,
        resident.id,
        source="import",
        at=now - timedelta(days=3),
        site_text="Example Site 7",
        nac=0x3A7,
        batch_id=12,
    )
    session.commit()
    return {"site": site.id, "resident": resident.id, "roamer": roamer.id, "stale": stale.id}


@pytest.fixture
def reader(read_token: str) -> dict[str, str]:
    return bearer(read_token)


def test_a_guest_gets_401_under_every_policy(
    client: TestClient, session: Session, heard: dict[str, int]
) -> None:
    from app.runtime_settings import invalidate

    try:
        for policy in ("public", "on_air_only", "hidden"):
            _set(session, "guest_radio_visibility", policy)
            assert client.get(f"/api/radios/{heard['resident']}/sightings").status_code == 401, policy
            assert client.get(f"/api/sites/{heard['site']}/roamers").status_code == 401, policy
            if policy == "public":
                # The radio record itself is public here — without where it was last heard.
                detail = client.get(f"/api/radios/{heard['resident']}").json()
                assert (detail["last_site_id"], detail["last_tgid"]) == (None, None)
                listed = client.get("/api/radios").json()["items"]
                assert all(row["last_site_id"] is None and row["last_tgid"] is None for row in listed)
    finally:
        invalidate()


def test_a_reader_sees_heard_rows_and_import_rows_marked_not_heard(
    client: TestClient, heard: dict[str, int], reader: dict[str, str]
) -> None:
    rows = client.get(f"/api/radios/{heard['resident']}/sightings", headers=reader).json()
    assert [row["source"] for row in rows] == ["event", "call", "import"]  # newest first
    event, call, imported = rows
    assert (call["site_name"], call["system_name"], call["tgid"], call["talkgroup_alias"], call["count"]) == (
        "North",
        "Home System",
        1101,
        "TG ALPHA",
        4,
    )
    assert call["heard"] and event["heard"] and event["tgid"] is None
    assert not imported["heard"]
    assert (imported["site_id"], imported["site_text"], imported["nac"], imported["batch_id"]) == (
        None,
        "Example Site 7",
        0x3A7,
        12,
    )
    # No batch table in this tree yet: the batch id stands alone.
    assert imported["origin"] is None
    assert client.get("/api/radios/999999/sightings", headers=reader).status_code == 404


def test_roamers_count_radios_by_their_home_system(
    client: TestClient, heard: dict[str, int], reader: dict[str, str]
) -> None:
    body = client.get(f"/api/sites/{heard['site']}/roamers", headers=reader).json()
    assert (body["site_name"], body["system_p25"], body["days"]) == ("North", 0x3A1, 30)
    # The 90-day-old radio is outside the window; the import row is never counted.
    assert (body["radios"], body["home"], body["roaming"], body["local"]) == (3, 1, 1, 1)
    kinds = [(group["kind"], group["home_system_name"], group["radios"]) for group in body["groups"]]
    assert kinds == [("home", "Home System", 1), ("roaming", "Away System", 1), ("local", None, 1)]
    home = body["groups"][0]
    assert home["sightings"] == 5  # 4 calls + 1 event, one radio
    (roamer,) = body["roamers"]
    assert (
        roamer["radio_pk"],
        roamer["label"],
        roamer["home_system_name"],
        roamer["count"],
        roamer["tgid"],
    ) == (
        heard["roamer"],
        "E9",
        "Away System",
        3,
        1101,
    )
    wider = client.get(f"/api/sites/{heard['site']}/roamers", params={"days": 120}, headers=reader).json()
    assert wider["roaming"] == 2
    assert [row["radio_pk"] for row in wider["roamers"]] == [heard["roamer"], heard["stale"]]
    assert client.get("/api/sites/999999/roamers", headers=reader).status_code == 404
