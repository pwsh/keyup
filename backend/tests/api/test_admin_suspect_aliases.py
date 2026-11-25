"""``/api/admin/radios/suspect-aliases`` (+ ``.csv``) and ``GET /api/radios?flag=`` (P8).

Admin-only and read-only (guest 401, read/write tokens 403); per-rule counts, the rule and
system filters, pagination, the CSV; the Radios page's flag filter for signed-in readers.
Synthetic fixtures only (the seed is ``tests/test_suspect_aliases.py``'s).
"""

from __future__ import annotations

import csv
import io

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import runtime_settings
from app.models import Setting
from app.services.suspect_aliases import CSV_COLUMNS, RULES
from tests.api.conftest import bearer
from tests.test_suspect_aliases import seed

URL = "/api/admin/radios/suspect-aliases"


def _seed(session: Session) -> dict[str, int]:
    pk = seed(session)
    # The seed's three CONSOLE radios are "shared" above a threshold of 2.
    session.add(Setting(key="suspect_shared_alias_min", value=2))
    session.commit()
    runtime_settings.invalidate()
    return pk


def test_guests_and_non_admins_are_refused(
    client: TestClient, session: Session, read_token: str, write_token: str
) -> None:
    _seed(session)
    for path in (URL, f"{URL}.csv"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=bearer(read_token)).status_code == 403
        assert client.get(path, headers=bearer(write_token)).status_code == 403


def test_the_report_counts_every_rule_and_lists_the_radios(
    client: TestClient, session: Session, admin_token: str
) -> None:
    pk = _seed(session)
    response = client.get(URL, headers=bearer(admin_token))
    assert response.status_code == 200, response.text
    body = response.json()
    lines = {line["rule"]: line for line in body["rules"]}
    assert list(lines) == list(RULES)
    assert {rule: line["count"] for rule, line in lines.items()} == {
        "head7": 2,
        "corrupt_chars": 2,
        "numeric_only": 2,
        "equals_radio_id": 1,
        "shared_alias": 3,
        "county_prefix_mismatch": 0,
        "test_keyword": 1,
        "conflicting_talker": 1,
    }
    # The county rule belongs to P4's setting, which is off.
    assert lines["county_prefix_mismatch"]["available"] is False
    assert lines["county_prefix_mismatch"]["note"]
    assert body["total"] == 11 and len(body["items"]) == 11
    assert [item["id"] for item in body["items"]] == sorted(item["id"] for item in body["items"])
    by_id = {item["id"]: item for item in body["items"]}
    numeric = by_id[pk["equals_radio_id"]]
    assert numeric["rules"] == ["numeric_only", "equals_radio_id"]
    assert numeric["system_name"] == "Alpha Net" and numeric["alias"] == "1000005"
    assert set(numeric["details"]) == {"numeric_only", "equals_radio_id"}
    assert by_id[pk["conflicting_talker"]]["alias"] is None
    assert pk["clean"] not in by_id


def test_rule_and_system_filters(client: TestClient, session: Session, admin_token: str) -> None:
    pk = _seed(session)
    one = client.get(URL, params={"rule": "test_keyword"}, headers=bearer(admin_token)).json()
    assert one["total"] == 1 and one["items"][0]["id"] == pk["test_keyword"]
    two = client.get(
        URL, params=[("rule", "head7"), ("rule", "conflicting_talker")], headers=bearer(admin_token)
    )
    assert {item["id"] for item in two.json()["items"]} == {
        pk["head7"],
        pk["head7_conf"],
        pk["conflicting_talker"],
    }
    beta = client.get(URL, params={"system": pk["beta_system"]}, headers=bearer(admin_token)).json()
    assert [item["id"] for item in beta["items"]] == [pk["beta"]]
    assert {line["rule"]: line["count"] for line in beta["rules"]}["corrupt_chars"] == 1
    assert client.get(URL, params={"rule": "nope"}, headers=bearer(admin_token)).status_code == 422


def test_pagination(client: TestClient, session: Session, admin_token: str) -> None:
    _seed(session)
    seen: list[int] = []
    for page in (1, 2, 3):
        body = client.get(URL, params={"page": page, "page_size": 4}, headers=bearer(admin_token)).json()
        assert body["total"] == 11 and body["page"] == page and body["page_size"] == 4
        seen += [item["id"] for item in body["items"]]
    assert len(seen) == 11 and len(set(seen)) == 11 and seen == sorted(seen)
    beyond = client.get(URL, params={"page": 4, "page_size": 4}, headers=bearer(admin_token)).json()
    assert beyond["items"] == [] and beyond["total"] == 11
    assert client.get(URL, params={"page_size": 501}, headers=bearer(admin_token)).status_code == 422


def test_the_csv(client: TestClient, session: Session, admin_token: str) -> None:
    pk = _seed(session)
    response = client.get(f"{URL}.csv", headers=bearer(admin_token))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "suspect-aliases.csv" in response.headers["content-disposition"]
    lines = list(csv.reader(io.StringIO(response.text)))
    assert tuple(lines[0]) == CSV_COLUMNS and len(lines) == 12
    rows = {int(line[0]): dict(zip(CSV_COLUMNS, line, strict=True)) for line in lines[1:]}
    assert rows[pk["equals_radio_id"]]["rules"] == "numeric_only;equals_radio_id"
    assert rows[pk["shared0"]]["details"] == "shared_alias: carried by 3 radio ids"
    only = client.get(f"{URL}.csv", params={"rule": "corrupt_chars"}, headers=bearer(admin_token))
    assert len(list(csv.reader(io.StringIO(only.text)))) == 3


def test_the_radios_page_flag_filter(
    client: TestClient, session: Session, admin_token: str, read_token: str
) -> None:
    pk = _seed(session)
    response = client.get("/api/radios", params={"flag": "shared_alias"}, headers=bearer(read_token))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 3
    assert {item["id"] for item in body["items"]} == {pk["shared0"], pk["shared1"], pk["shared2"]}
    both = client.get(
        "/api/radios",
        params=[("flag", "test_keyword"), ("flag", "conflicting_talker")],
        headers=bearer(read_token),
    ).json()
    assert {item["id"] for item in both["items"]} == {pk["test_keyword"], pk["conflicting_talker"]}
    narrowed = client.get(
        "/api/radios",
        params={"flag": "corrupt_chars", "system": pk["beta_system"]},
        headers=bearer(read_token),
    ).json()
    assert [item["id"] for item in narrowed["items"]] == [pk["beta"]]
    none = client.get(
        "/api/radios", params={"flag": "county_prefix_mismatch"}, headers=bearer(admin_token)
    ).json()
    assert none["total"] == 0 and none["items"] == []
    # Staff-only, whatever the guest radio policy.
    assert client.get("/api/radios", params={"flag": "shared_alias"}).status_code in (401, 403)
    assert client.get("/api/radios", params={"flag": "nope"}, headers=bearer(read_token)).status_code == 422
