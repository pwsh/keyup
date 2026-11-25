"""``/api/admin/radios/prefix-rules`` and ``/api/admin/radios/suggestions/{accept,reject}`` (P4).

Admin-only (guest 401, read/write tokens 403), CSRF for a cookie session like every admin
mutation; rule CRUD with live counts; accepting writes the real column, rejecting is
remembered; ``GET /api/radios?suggested=`` for signed-in readers only.  Synthetic prefixes
and agencies only (the deployment's own table lives in its database).
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth import NO_CSRF_PATHS, OPEN_MUTATION_PATHS, hash_password
from app.models import Agency, Radio, System, User
from tests.api.conftest import CSRF_HEADERS, bearer

RULES = "/api/admin/radios/prefix-rules"
ACCEPT = "/api/admin/radios/suggestions/accept"
REJECT = "/api/admin/radios/suggestions/reject"


def _seed(session: Session) -> dict[str, int]:
    alpha = System(name="Alpha Net")
    session.add(alpha)
    session.add_all(
        [
            Agency(code="AGY_A", name="AGENCY A", short_name="A", kind="fire"),
            Agency(code="AGY_B", name="AGENCY B", short_name="B", kind="ems"),
        ]
    )
    session.flush()
    radios = {
        "e1": Radio(system_id=alpha.id, radio_id=100001, alias="ZZ-E1", alias_source="talker"),
        "e2": Radio(system_id=alpha.id, radio_id=100002, alias="zz-e2", alias_source="import"),
        "other": Radio(system_id=alpha.id, radio_id=100003, alias="OTHER"),
    }
    session.add_all(radios.values())
    session.commit()
    return {name: radio.id for name, radio in radios.items()} | {"system": alpha.id}


def test_the_routes_keep_csrf() -> None:
    for path in (RULES, ACCEPT, REJECT):
        assert path not in NO_CSRF_PATHS and path not in OPEN_MUTATION_PATHS


def test_guests_and_non_admins_are_refused(
    client: TestClient, session: Session, read_token: str, write_token: str
) -> None:
    ids = _seed(session)
    body = {"prefix": "ZZ-", "agency_code": "AGY_A"}
    decision = {"ids": [ids["e1"]]}
    assert client.get(RULES).status_code == 401
    assert client.post(RULES, json=body, headers=CSRF_HEADERS).status_code == 401
    assert client.post(ACCEPT, json=decision, headers=CSRF_HEADERS).status_code == 401
    for token in (read_token, write_token):
        headers = bearer(token)
        assert client.get(RULES, headers=headers).status_code == 403
        assert client.post(RULES, json=body, headers=headers).status_code == 403
        assert client.patch(f"{RULES}/1", json={"notes": "x"}, headers=headers).status_code == 403
        assert client.delete(f"{RULES}/1", headers=headers).status_code == 403
        assert client.post(ACCEPT, json=decision, headers=headers).status_code == 403
        assert client.post(REJECT, json=decision, headers=headers).status_code == 403


def test_a_cookie_admin_needs_the_csrf_header(client: TestClient, session: Session) -> None:
    _seed(session)
    session.add(
        User(username="boss", display_name="Boss", password_hash=hash_password("pw-pw-pw-pw-1"), scopes=["admin"])
    )
    session.commit()
    login = client.post(
        "/api/auth/login", json={"username": "boss", "password": "pw-pw-pw-pw-1"}, headers=CSRF_HEADERS
    )
    assert login.status_code == 200
    body = {"prefix": "ZZ-", "agency_code": "AGY_A"}
    assert client.post(RULES, json=body).status_code == 403
    assert client.post(RULES, json=body, headers=CSRF_HEADERS).status_code == 201


def test_rule_crud_with_live_counts(client: TestClient, session: Session, admin_token: str) -> None:
    ids = _seed(session)
    admin = bearer(admin_token)
    created = client.post(RULES, json={"prefix": " zz- ", "agency_code": "AGY_A", "notes": "fire"}, headers=admin)
    assert created.status_code == 201, created.text
    rule = created.json()
    assert (rule["prefix"], rule["agency_code"], rule["kind"], rule["created_by"]) == (
        "zz-",
        "AGY_A",
        None,
        "token:tests-admin",
    )
    # live: both ZZ- radios match and carry the suggestion already
    assert (rule["matching"], rule["suggested"]) == (2, 2)
    radio = session.get(Radio, ids["e1"])
    session.refresh(radio)
    assert (radio.agency_suggested, radio.agency_code) == ("AGY_A", None)

    # one rule per prefix and scope; refs are checked
    assert client.post(RULES, json={"prefix": "ZZ-", "kind": "mobile"}, headers=admin).status_code == 409
    assert client.post(RULES, json={"prefix": "QQ", "agency_code": "NOPE"}, headers=admin).status_code == 422
    assert client.post(RULES, json={"prefix": "QQ"}, headers=admin).status_code == 422
    assert client.post(RULES, json={"prefix": "QQ", "kind": "unknown"}, headers=admin).status_code == 422
    assert client.post(RULES, json={"prefix": "QQ", "kind": "mobile", "system_id": 999}, headers=admin).status_code == 422

    # a longer, system-scoped rule takes one radio over
    longer = client.post(
        RULES,
        json={"prefix": "ZZ-E2", "agency_code": "AGY_B", "kind": "portable", "system_id": ids["system"]},
        headers=admin,
    ).json()
    listing = client.get(RULES, headers=admin).json()
    counts = {item["prefix"]: (item["matching"], item["suggested"]) for item in listing["items"]}
    assert counts == {"zz-": (2, 1), "ZZ-E2": (1, 1)}
    assert listing["items"][1]["system_name"] == "Alpha Net"
    assert listing["suggested"] == {"agency": 2, "kind": 1, "home_system": 0}
    assert listing["county_prefix"] == {"enabled": False, "digits": 2, "suggested": 0}

    # PATCH: only what is sent; must still suggest something
    patched = client.patch(f"{RULES}/{longer['id']}", json={"agency_code": None}, headers=admin)
    assert patched.status_code == 200, patched.text
    assert (patched.json()["agency_code"], patched.json()["kind"]) == (None, "portable")
    assert client.patch(f"{RULES}/{longer['id']}", json={"kind": None}, headers=admin).status_code == 422
    assert client.patch(f"{RULES}/{longer['id']}", json={"prefix": "zz-"}, headers=admin).status_code == 200
    assert client.patch(f"{RULES}/999", json={"notes": "x"}, headers=admin).status_code == 404

    # DELETE re-evaluates: the suggestions it made go
    assert client.delete(f"{RULES}/{rule['id']}", headers=admin).status_code == 204
    assert client.delete(f"{RULES}/{rule['id']}", headers=admin).status_code == 404
    session.expire_all()
    assert session.get(Radio, ids["e1"]).agency_suggested is None


def test_accept_and_reject(client: TestClient, session: Session, admin_token: str) -> None:
    ids = _seed(session)
    admin = bearer(admin_token)
    rule = client.post(RULES, json={"prefix": "ZZ-", "agency_code": "AGY_A", "kind": "mobile"}, headers=admin).json()

    assert client.post(ACCEPT, json={}, headers=admin).status_code == 422
    assert client.post(ACCEPT, json={"ids": [ids["e1"]], "rule_id": rule["id"]}, headers=admin).status_code == 422
    assert client.post(ACCEPT, json={"ids": [1], "fields": ["alias"]}, headers=admin).status_code == 422

    accepted = client.post(ACCEPT, json={"ids": [ids["e1"]], "fields": ["agency"]}, headers=admin)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["by_field"] == {"agency": 1, "kind": 0, "home_system": 0}
    session.expire_all()
    e1 = session.get(Radio, ids["e1"])
    assert (e1.agency_code, e1.agency_suggested, e1.kind, e1.kind_suggested) == ("AGY_A", None, "unknown", "mobile")

    rejected = client.post(REJECT, json={"rule_id": rule["id"], "fields": ["kind"]}, headers=admin)
    assert rejected.json()["by_field"]["kind"] == 2
    session.expire_all()
    for name in ("e1", "e2"):
        radio = session.get(Radio, ids[name])
        assert radio.kind == "unknown" and radio.kind_suggested is None
        assert radio.suggestion_meta["rejected"][0]["value"] == "mobile"

    # a rule change re-evaluates, and the rejected kind does not come back
    client.patch(f"{RULES}/{rule['id']}", json={"notes": "again"}, headers=admin)
    session.expire_all()
    assert session.get(Radio, ids["e2"]).kind_suggested is None
    assert session.get(Radio, ids["e2"]).agency_suggested == "AGY_A"
    by_rule = client.post(ACCEPT, json={"rule_id": rule["id"]}, headers=admin).json()
    assert by_rule["radios"] == 1
    session.expire_all()
    assert session.get(Radio, ids["e2"]).agency_code == "AGY_A"


def test_the_suggested_filter_is_for_signed_in_readers(
    client: TestClient, session: Session, admin_token: str, read_token: str
) -> None:
    ids = _seed(session)
    client.post(RULES, json={"prefix": "ZZ-E1", "kind": "console"}, headers=bearer(admin_token))
    assert client.get("/api/radios", params={"suggested": "kind"}).status_code == 401
    response = client.get("/api/radios", params={"suggested": "kind"}, headers=bearer(read_token))
    assert response.status_code == 200
    items = response.json()["items"]
    assert [row["id"] for row in items] == [ids["e1"]]
    assert items[0]["kind_suggested"] == "console"
    assert items[0]["suggestion_meta"]["kind"]["evidence"] == "alias 'ZZ-E1' starts with 'ZZ-E1'"
    both = client.get(
        "/api/radios", params=[("suggested", "agency"), ("suggested", "kind")], headers=bearer(read_token)
    )
    assert [row["id"] for row in both.json()["items"]] == [ids["e1"]]
    assert client.get("/api/radios", params={"suggested": "nope"}, headers=bearer(read_token)).status_code == 422
