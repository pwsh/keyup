"""``guest_radio_visibility``: what a guest is shown of the radios (P6, P6b).

Every surface is checked for a guest under each of the three values and for a signed-in
reader, who always sees everything.  The aliases and roster names here are synthetic
(``UNIT_A1``, ``TALKER_A1``, ``PERSON_A1``); none comes from a real alias list or roster.

P6b: the roster's names — the unit callsign a call's label is built from, the current
unit and person, unit/person suggestions, ``?unit=`` and ``GET /roster`` — are a guest's
under ``public`` and ``on_air_only``; only ``hidden`` withholds them.

The rest of the suite runs with ``GUEST_RADIO_VISIBILITY=public`` (tests/conftest.py); here
each value is written into the settings table, which is how Admin → Settings changes it.
"""

from __future__ import annotations

import csv
import io
import json
import time
from datetime import UTC, datetime
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models import (
    AudioJob,
    Call,
    CallSource,
    ExternalLink,
    Person,
    Radio,
    RadioAssignment,
    RadioEvent,
    Setting,
    Unit,
)
from app.runtime_settings import invalidate
from tests.api.conftest import Archive, bearer
from tests.conftest import requires_db

pytestmark = requires_db

POLICIES = ("public", "on_air_only", "hidden")
STORED_ALIAS = "UNIT_A1"
TALKER_ALIAS = "TALKER_A1"
SOURCE_TAG = "TAG_A1"
#: The fixture call's radio is ``FROM_9200006``, and the archive fixture gives it unit E1.
RADIO_NUMBER = 9200006
UNIT_ID = "E1"
#: The roster rows the target radio is assigned to (P6b).
UNIT_NAME = "UNIT_NAME_A1"
PERSON_NAME = "PERSON_A1"
PERSON_RANK = "RANK_A1"
PERSON_BADGE = "BADGE_A1"
UNIT_NOTES = "NOTES_A1"


# ---- fixtures ------------------------------------------------------------------------


def set_policy(session: Session, policy: str) -> None:
    row = session.get(Setting, "guest_radio_visibility")
    if row is None:
        session.add(Setting(key="guest_radio_visibility", value=policy, updated_by="tests"))
    else:
        row.value = policy
    session.commit()
    invalidate()


@pytest.fixture
def target(session: Session, archive: Archive) -> Call:
    """The transcribed call, with a stored alias, an on-air talker alias and a source tag."""
    call = session.get(Call, archive.transcribed_id)
    radio = session.get(Radio, call.radio_id)
    radio.alias = STORED_ALIAS
    call.talker_alias = TALKER_ALIAS
    for source in session.query(CallSource).filter(CallSource.call_id == call.id):
        source.tag = SOURCE_TAG
    call.raw_meta = {**(call.raw_meta or {}), "srcList": [{"src": RADIO_NUMBER, "tag": SOURCE_TAG}]}
    # The roster: the radio is Unit E1's and PERSON_A1's (written directly, as the
    # assignment service would leave them; radios.unit_id already reads E1).
    unit = Unit(callsign=UNIT_ID, name=UNIT_NAME, kind="vehicle", notes=UNIT_NOTES)
    person = Person(name=PERSON_NAME, rank=PERSON_RANK, badge=PERSON_BADGE, notes=UNIT_NOTES)
    session.add_all([unit, person])
    session.flush()
    session.add_all(
        [
            RadioAssignment(radio_pk=radio.id, unit_id=unit.id),
            RadioAssignment(radio_pk=radio.id, person_id=person.id),
        ]
    )
    # Feeds publish only finished records: no audio pass still to come.
    session.execute(update(AudioJob).values(status="done", finished_at=datetime.now(UTC)))
    session.commit()
    return call


@pytest.fixture(params=POLICIES)
def policy(request: pytest.FixtureRequest, session: Session) -> str:
    set_policy(session, request.param)
    yield request.param
    invalidate()


@pytest.fixture(params=["guest", "signed_in"])
def reader(request: pytest.FixtureRequest, read_token: str) -> dict[str, str]:
    return {} if request.param == "guest" else bearer(read_token)


def expected(policy: str, headers: dict[str, str]) -> dict[str, object]:
    """What the target call's radio fields read as for this reader."""
    if headers or policy == "public":
        return {
            "radio_label": UNIT_ID,
            "unit_id": UNIT_ID,
            "talker_alias": TALKER_ALIAS,
            "radio_raw": str(RADIO_NUMBER),
        }
    if policy == "on_air_only":
        # The roster's callsign is a guest's (P6b); the stored alias never is.
        return {
            "radio_label": UNIT_ID,
            "unit_id": UNIT_ID,
            "talker_alias": TALKER_ALIAS,
            "radio_raw": str(RADIO_NUMBER),
        }
    return {"radio_label": None, "unit_id": None, "talker_alias": None, "radio_raw": None}


def directory_open(policy: str, headers: dict[str, str]) -> bool:
    return bool(headers) or policy == "public"


def roster_open(policy: str, headers: dict[str, str]) -> bool:
    """The roster's names: everybody's but a guest's under ``hidden``."""
    return bool(headers) or policy != "hidden"


def radio_fields(row: dict) -> dict[str, object]:
    return {key: row.get(key) for key in ("radio_label", "unit_id", "talker_alias", "radio_raw")}


# ---- the setting itself --------------------------------------------------------------


def test_the_shipped_default_is_on_air_only() -> None:
    from app.config import Settings
    from app.runtime_settings import SETTINGS_OPTIONS, SETTINGS_SPEC

    assert Settings.model_fields["guest_radio_visibility"].default == "on_air_only"
    assert SETTINGS_OPTIONS["guest_radio_visibility"] == list(POLICIES)
    assert any(key == "guest_radio_visibility" and group == "Access" for key, _, group, *_ in SETTINGS_SPEC)


def test_the_environment_spelling_is_forgiving() -> None:
    from app.config import Settings

    assert (
        Settings(_env_file=None, guest_radio_visibility="ON-AIR-ONLY").guest_radio_visibility == "on_air_only"
    )
    assert Settings(_env_file=None, guest_radio_visibility="").guest_radio_visibility == "on_air_only"


def test_admin_settings_accepts_only_the_three_values(
    client: TestClient, session: Session, admin_token: str
) -> None:
    ok = client.put(
        "/api/admin/settings", json={"guest_radio_visibility": "hidden"}, headers=bearer(admin_token)
    )
    assert ok.status_code == 200, ok.text
    invalidate()
    assert client.get("/api/auth/me").json()["guest_radio_visibility"] == "hidden"
    bad = client.put(
        "/api/admin/settings", json={"guest_radio_visibility": "sometimes"}, headers=bearer(admin_token)
    )
    assert bad.status_code == 422


def test_the_alias_rule() -> None:
    from types import SimpleNamespace

    from app.services.visibility import guest_alias

    def at(policy: str) -> SimpleNamespace:
        return SimpleNamespace(guest_radio_visibility=policy)

    assert guest_alias("X", None, at("public")) == "X"
    assert guest_alias("X", "talker", at("public")) == "X"
    assert guest_alias("X", "talker", at("on_air_only")) == "X"
    # No provenance yet means "not known to be from the air": withheld.
    assert guest_alias("X", None, at("on_air_only")) is None
    assert guest_alias("X", "recorder", at("on_air_only")) is None
    assert guest_alias("X", "import", at("on_air_only")) is None
    assert guest_alias("X", "talker", at("hidden")) is None
    assert guest_alias(None, "talker", at("public")) is None


def test_the_roster_rule() -> None:
    from types import SimpleNamespace

    from app.services.visibility import guest_radio_label, guest_roster, guest_roster_name

    def at(policy: str) -> SimpleNamespace:
        return SimpleNamespace(guest_radio_visibility=policy)

    assert guest_roster(at("public")) and guest_roster(at("on_air_only"))
    assert not guest_roster(at("hidden"))
    assert guest_roster_name("E1", at("public")) == "E1"
    assert guest_roster_name("E1", at("on_air_only")) == "E1"
    assert guest_roster_name("E1", at("hidden")) is None
    # The label: the callsign first, a stored alias never under on_air_only, then the id.
    label = {"unit_id": "E1", "alias": "STORED", "number": 5}
    assert guest_radio_label(at("on_air_only"), **label) == "E1"
    assert guest_radio_label(at("on_air_only"), alias="STORED", number=5) == "5"
    assert guest_radio_label(at("public"), alias="STORED", number=5) == "STORED"
    assert guest_radio_label(at("hidden"), **label) is None


@pytest.mark.parametrize("policy", POLICIES)
def test_a_private_calls_far_end_keeps_its_callsign(policy: str) -> None:
    """``target_radio_label`` is rebuilt from the far end's roster callsign, as the near end's is."""
    from types import SimpleNamespace

    from app.services.visibility import redact_call_mapping

    row = {
        "radio_label": "STORED_NEAR",
        "unit_id": None,
        "radio_number": 11,
        "radio_raw": "11",
        "target_radio_label": "E9",
        "target_unit_id": "E9",
        "target_radio_number": 22,
        "talker_alias": None,
    }
    out = redact_call_mapping(dict(row), SimpleNamespace(guest_radio_visibility=policy))
    want = {"public": ("STORED_NEAR", "E9"), "on_air_only": ("11", "E9"), "hidden": (None, None)}
    assert (out["radio_label"], out["target_radio_label"]) == want[policy]


def test_me_reports_the_policy(client: TestClient, session: Session, policy: str, read_token: str) -> None:
    guest = client.get("/api/auth/me").json()
    assert guest["guest_radio_visibility"] == policy
    assert guest["radio_visibility"] == policy
    signed = client.get("/api/auth/me", headers=bearer(read_token)).json()
    assert signed["guest_radio_visibility"] == policy
    assert signed["radio_visibility"] == "public"


# ---- the radio directory -------------------------------------------------------------


def test_the_radio_directory(client: TestClient, target: Call, policy: str, reader: dict[str, str]) -> None:
    pk = target.radio_id
    paths = [
        "/api/radios",
        f"/api/radios/{pk}",
        f"/api/radios/{pk}/affiliations",
        f"/api/radios/{pk}/history",
        f"/api/radios/{pk}/events",
        f"/api/radios/{pk}/assignments",
    ]
    want = 200 if directory_open(policy, reader) else 401
    for path in paths:
        assert client.get(path, headers=reader).status_code == want, path
    if want == 200:
        rows = client.get("/api/radios", headers=reader).json()["items"]
        assert any(row["alias"] == STORED_ALIAS for row in rows)


def test_rankings_and_suggestions(
    client: TestClient, session: Session, target: Call, policy: str, reader: dict[str, str]
) -> None:
    open_ = directory_open(policy, reader)
    facets = client.get("/api/calls/facets", headers=reader).json()
    assert bool(facets["radio"]) is open_
    assert bool(client.get("/api/stats/radios", headers=reader).json()) is open_
    tg_stats = client.get(f"/api/talkgroups/{target.talkgroup_id}/stats", headers=reader).json()
    assert bool(tg_stats["top_radios"]) is open_

    session.add(
        RadioEvent(
            at=datetime.now(UTC),
            site_id=target.site_id,
            kind="unit_registration",
            radio_pk=target.radio_id,
            radio_id=RADIO_NUMBER,
        )
    )
    session.commit()
    summary = client.get(f"/api/sites/{target.site_id}/radio-events/summary", headers=reader).json()
    assert bool(summary["top_radios"]) is open_

    kinds = {
        row["kind"] for row in client.get("/api/search/suggest", params={"q": "UNIT_"}, headers=reader).json()
    }
    # A stored radio alias is the directory by name; the roster's names are not (P6b).
    assert ("radio" in kinds) is open_
    roster = roster_open(policy, reader)
    units = {
        row["kind"] for row in client.get("/api/search/suggest", params={"q": "E1"}, headers=reader).json()
    }
    assert ("unit" in units) is roster
    people = [
        row
        for row in client.get("/api/search/suggest", params={"q": "PERSON_"}, headers=reader).json()
        if row["kind"] == "person"
    ]
    assert bool(people) is roster
    if people:
        # A rank is roster detail, not a name: a guest under on_air_only is not given it.
        assert people[0]["value"] == PERSON_NAME
        assert people[0].get("label") == (PERSON_RANK if open_ else None)


def test_radio_and_unit_filters(
    client: TestClient, target: Call, policy: str, reader: dict[str, str]
) -> None:
    by_radio = 200 if directory_open(policy, reader) else 401
    # ``?unit=`` names a roster callsign, which a guest sees on every call unless hidden.
    by_unit = 200 if roster_open(policy, reader) else 401
    for params, want in (({"radio": target.radio_id}, by_radio), ({"unit": UNIT_ID}, by_unit)):
        for path in ("/api/calls", "/api/search", "/api/calls/export"):
            assert client.get(path, params=params, headers=reader).status_code == want, (path, params)
    if by_unit == 200:
        rows = client.get("/api/calls", params={"unit": UNIT_ID}, headers=reader).json()["items"]
        assert target.id in {row["id"] for row in rows}


def test_the_roster(client: TestClient, target: Call, policy: str, reader: dict[str, str]) -> None:
    """``GET /roster`` is callsigns and names only; the full roster records stay signed-in."""
    names = client.get("/api/roster", headers=reader)
    assert names.status_code == (200 if roster_open(policy, reader) else 401)
    if names.status_code == 200:
        body = names.json()
        unit = next(u for u in body["units"] if u["callsign"] == UNIT_ID)
        assert set(unit) == {"id", "callsign", "name"} and unit["name"] == UNIT_NAME
        person = next(p for p in body["personnel"] if p["name"] == PERSON_NAME)
        assert set(person) == {"id", "name"}
        for secret in (PERSON_RANK, PERSON_BADGE, UNIT_NOTES):
            assert secret not in names.text
        only = client.get("/api/roster", params={"q": "PERSON_"}, headers=reader).json()
        assert only["units"] == [] and [p["name"] for p in only["personnel"]] == [PERSON_NAME]
    full = 200 if reader else 401
    for path in ("/api/units", "/api/personnel", "/api/units/export", "/api/personnel/export"):
        assert client.get(path, headers=reader).status_code == full, path


# ---- a guest's call views ------------------------------------------------------------


def test_the_call_list_and_search(
    client: TestClient, target: Call, policy: str, reader: dict[str, str]
) -> None:
    rows = client.get("/api/calls", params={"page_size": 50}, headers=reader).json()["items"]
    row = next(r for r in rows if r["id"] == target.id)
    assert radio_fields(row) == expected(policy, reader)
    hits = client.get("/api/search", params={"q": "structure fire"}, headers=reader).json()["items"]
    assert radio_fields(next(h["call"] for h in hits if h["call"]["id"] == target.id)) == expected(
        policy, reader
    )


def test_the_call_detail(client: TestClient, target: Call, policy: str, reader: dict[str, str]) -> None:
    body = client.get(f"/api/calls/{target.id}", headers=reader).json()
    assert radio_fields(body) == expected(policy, reader)
    full = directory_open(policy, reader)
    assert (body["radio"] is not None) is full
    # Who the roster says holds the radio: callsign and name, unless hidden (P6b).
    if roster_open(policy, reader):
        assert body["radio_unit"]["callsign"] == UNIT_ID and body["radio_unit"]["name"] == UNIT_NAME
        assert body["radio_person"]["name"] == PERSON_NAME
    else:
        assert body["radio_unit"] is None and body["radio_person"] is None
    if not full:
        for secret in (PERSON_RANK, PERSON_BADGE, UNIT_NOTES):
            assert secret not in json.dumps(body)
    if full:
        assert body["radio"]["alias"] == STORED_ALIAS
        assert body["raw"]["raw_meta"]["srcList"][0]["tag"] == SOURCE_TAG
        assert body["sources"][0]["tag"] == SOURCE_TAG
    else:
        assert body["raw"]["raw_meta"] == {} and body["raw"]["id3"] == {}
        if policy == "on_air_only":
            source = body["sources"][0]
            # A source resolved to the target radio is labeled by its roster callsign.
            want = UNIT_ID if source["radio_id"] == target.radio_id else str(RADIO_NUMBER)
            assert source["radio_label"] == want
            assert source["tag"] is None
        else:
            assert body["sources"] == []
    assert STORED_ALIAS not in json.dumps(body) or full


def test_the_export(client: TestClient, target: Call, policy: str, reader: dict[str, str]) -> None:
    rows = list(csv.DictReader(io.StringIO(client.get("/api/calls/export", headers=reader).text)))
    row = next(r for r in rows if int(r["id"]) == target.id)
    want = {k: ("" if v is None else v) for k, v in expected(policy, reader).items()}
    assert {k: row[k] for k in want} == want
    if not directory_open(policy, reader) and policy == "hidden":
        assert row["radio_number"] == "" and row["radio_id"] == ""


def test_the_transcript_embed(client: TestClient, target: Call, policy: str, reader: dict[str, str]) -> None:
    first = client.get("/api/transcripts/recent", headers=reader).json()
    older = client.get(
        "/api/transcripts/recent", params={"cursor": first["next_cursor"]}, headers=reader
    ).json()
    row = next(r for r in older["items"] if r["id"] == target.id)
    assert row["radio_label"] == expected(policy, reader)["radio_label"]


def test_links(
    client: TestClient, session: Session, target: Call, policy: str, reader: dict[str, str]
) -> None:
    session.add(ExternalLink(call_id=target.id, source="cad", external_id="P6-1"))
    session.commit()
    body = client.get("/api/links/cad/P6-1", headers=reader).json()
    assert radio_fields(body["calls"][0]) == expected(policy, reader)


def test_the_conversation(
    client: TestClient, session: Session, target: Call, policy: str, reader: dict[str, str]
) -> None:
    if target.conversation_id is None:
        pytest.skip("the fixture call is not in a conversation")
    body = client.get(f"/api/conversations/{target.conversation_id}", headers=reader).json()
    row = next(c for c in body["calls"] if c["id"] == target.id)
    assert radio_fields(row) == expected(policy, reader)


def test_feeds_always_show_the_guest_view(
    client: TestClient, target: Call, policy: str, write_token: str
) -> None:
    """A feed is read without signing in, so it is a guest's view whoever made it."""
    feed = client.post("/api/feeds", json={"name": "All", "query": {}}, headers=bearer(write_token)).json()
    token = feed["rss_url"].rsplit("/", 1)[-1].removesuffix(".rss")
    documents = [f"/api/feeds/{token}.rss", "/api/feeds/preset/all.rss"]
    want = expected(policy, {})["radio_label"]
    for path in documents:
        root = ET.fromstring(client.get(path).text)
        item = next(
            i for i in root.find("channel").findall("item") if i.findtext("guid").endswith(f"/{target.id}")
        )
        body = item.findtext("description")
        if want is None:
            assert "radio " not in body.split("\n")[-1]
        else:
            assert f"radio {want}" in body
        assert (STORED_ALIAS not in ET.tostring(root, encoding="unicode")) or policy == "public"


def _wait_for_bus() -> None:
    from app.live import bus

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not bus.connected:
        time.sleep(0.05)


def test_the_live_feed(
    client: TestClient, session: Session, target: Call, policy: str, reader: dict[str, str]
) -> None:
    from app.db import notify

    _wait_for_bus()
    # A copy: the test client adds its upgrade headers to the dict it is handed.
    with client.websocket_connect("/api/live", headers=dict(reader)) as socket:
        socket.send_text(json.dumps({}))
        assert json.loads(socket.receive_text())["type"] == "filter.ok"
        notify(session, "call.new", {"id": target.id})
        session.commit()
        frame = json.loads(socket.receive_text())
        while frame["type"] != "call.new":
            frame = json.loads(socket.receive_text())
        assert radio_fields(frame["call"]) == expected(policy, reader)

        for frame, open_ in (
            ({"radio": [target.radio_id]}, directory_open(policy, reader)),
            ({"unit": [UNIT_ID]}, roster_open(policy, reader)),
        ):
            socket.send_text(json.dumps(frame))
            answer = json.loads(socket.receive_text())
            while answer["type"] not in ("filter.ok", "error"):
                answer = json.loads(socket.receive_text())
            assert (answer["type"] == "filter.ok") is open_, frame


# ---- alias provenance (P1): staff-only under every policy ------------------------------

PROVENANCE = ("alias_source", "alias_confidence", "alias_updated_at")


@pytest.fixture
def provenanced(session: Session, target: Call) -> Call:
    """The target radio's alias with a source, a confidence, a time and a candidate."""
    from app.models import RadioAliasCandidate

    radio = session.get(Radio, target.radio_id)
    radio.alias_source = "import"
    radio.alias_confidence = "head7"
    radio.alias_updated_at = datetime(2026, 11, 1, tzinfo=UTC)
    session.add(
        RadioAliasCandidate(
            radio_pk=radio.id,
            source="talker",
            value=TALKER_ALIAS,
            confidence="full",
            first_seen_at=datetime(2026, 10, 1, tzinfo=UTC),
            last_seen_at=datetime(2026, 11, 1, tzinfo=UTC),
            sightings=4,
        )
    )
    session.commit()
    return target


def test_alias_provenance_never_reaches_a_guest(
    client: TestClient, provenanced: Call, policy: str, reader: dict[str, str]
) -> None:
    pk = provenanced.radio_id
    signed_in = bool(reader)
    radio_bodies: list[dict] = []
    if directory_open(policy, reader):
        listed = client.get("/api/radios", headers=reader).json()["items"]
        radio_bodies.append(next(row for row in listed if row["id"] == pk))
        detail = client.get(f"/api/radios/{pk}", headers=reader).json()
        radio_bodies.append(detail)
        candidates = detail["alias_candidates"]
        if signed_in:
            assert [(c["source"], c["value"], c["sightings"]) for c in candidates] == [
                ("talker", TALKER_ALIAS, 4)
            ]
        else:
            assert candidates == []
    call = client.get(f"/api/calls/{provenanced.id}", headers=reader).json()
    if call["radio"] is not None:
        radio_bodies.append(call["radio"])
    # Under ``public`` a guest still reads the radio records — just not their provenance.
    assert len(radio_bodies) == (3 if directory_open(policy, reader) else 0)
    for body in radio_bodies:
        assert body["alias"] == STORED_ALIAS
        got = {key: body[key] for key in PROVENANCE}
        if signed_in:
            assert got == {
                "alias_source": "import",
                "alias_confidence": "head7",
                "alias_updated_at": "2026-11-01T00:00:00Z",
            }
        else:
            assert got == dict.fromkeys(PROVENANCE)


def test_alias_names_match_the_model_constants() -> None:
    from typing import get_args

    from app.models import ALIAS_CONFIDENCES, ALIAS_SOURCES
    from app.schemas import AliasConfidenceName, AliasSourceName

    assert get_args(AliasSourceName) == ALIAS_SOURCES
    assert get_args(AliasConfidenceName) == ALIAS_CONFIDENCES


# ---- inference suggestions (P4): staff-only under every policy ------------------------

SUGGESTION_FIELDS = ("agency_suggested", "kind_suggested", "home_system_suggested", "suggestion_meta")


@pytest.fixture
def suggested(session: Session, target: Call) -> Call:
    """The target radio with a suggestion in every field (written directly, as a run would)."""
    from app.models import Agency

    session.add(Agency(code="AGY_S", name="SUGGESTED AGENCY", short_name="SA", kind="fire"))
    session.flush()
    radio = session.get(Radio, target.radio_id)
    radio.agency_suggested = "AGY_S"
    radio.kind_suggested = "mobile"
    radio.home_system_suggested = 52
    radio.suggestion_meta = {
        "agency": {"rule_id": 1, "rule": "prefix ZZ-", "evidence": "synthetic", "confidence": "high"},
        "rejected": [{"field": "kind", "value": "console", "rule_id": 2}],
    }
    session.commit()
    return target


def test_suggestions_never_reach_a_guest(
    client: TestClient, suggested: Call, policy: str, reader: dict[str, str]
) -> None:
    from app.services.visibility import STAFF_RADIO_FIELDS

    assert set(SUGGESTION_FIELDS) <= set(STAFF_RADIO_FIELDS)
    pk = suggested.radio_id
    signed_in = bool(reader)
    bodies: list[dict] = []
    if directory_open(policy, reader):
        listed = client.get("/api/radios", headers=reader).json()["items"]
        bodies.append(next(row for row in listed if row["id"] == pk))
        bodies.append(client.get(f"/api/radios/{pk}", headers=reader).json())
    else:
        assert client.get("/api/radios", headers=reader).status_code == 401
    call = client.get(f"/api/calls/{suggested.id}", headers=reader).json()
    if call["radio"] is not None:
        bodies.append(call["radio"])
    assert len(bodies) == (3 if directory_open(policy, reader) else 0)
    for body in bodies:
        got = {key: body[key] for key in SUGGESTION_FIELDS}
        if signed_in:
            assert got["agency_suggested"] == "AGY_S" and got["home_system_suggested"] == 52
            assert got["suggestion_meta"]["rejected"][0]["value"] == "console"
        else:
            assert got == dict.fromkeys(SUGGESTION_FIELDS)
    # The filter would say which radios carry one: closed to a guest under every policy.
    status = client.get("/api/radios", params={"suggested": "agency"}, headers=reader).status_code
    assert status == (200 if signed_in else 401)
