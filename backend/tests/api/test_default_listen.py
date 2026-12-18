"""``default_listen_categories``: the talkgroup categories Live and Calls open on.

The setting is read by the browser, not by a query: a URL with no ``category`` parameter
means these categories on Live and Calls, and ``category=all`` means every one.  So the
backend's whole part is the setting itself (declared, validated, editable in Admin →
Settings) and its exposure on ``GET /api/auth/me``, which every visitor reads, guests
included.  The categories here are generic ones (``law``, ``fire``), never a real channel.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Setting
from app.runtime_settings import SETTINGS_SPEC, invalidate
from tests.api.conftest import bearer
from tests.conftest import requires_db

DEFAULT = ["law", "fire", "ems", "multi", "interop"]


# ---- the setting itself (no database) ---------------------------------------------------


def test_the_shipped_default_is_the_emergency_services() -> None:
    assert Settings(_env_file=None).default_listen_categories == DEFAULT


def test_it_is_a_runtime_setting_in_the_listening_group() -> None:
    rows = [row for row in SETTINGS_SPEC if row[0] == "default_listen_categories"]
    assert len(rows) == 1
    _key, kind, group, label, description = rows[0]
    assert kind == "string"
    assert group == "Listening"
    assert label
    assert "category=all" in description


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("law,fire", ["law", "fire"]),
        (" Law , FIRE ;ems ", ["law", "fire", "ems"]),
        ("law,law,fire", ["law", "fire"]),
        (["fire", "EMS"], ["fire", "ems"]),
        ("all", []),
        ("ALL", []),
        ("", DEFAULT),
        # How `all` is stored in the settings table: an empty list stays empty.
        ([], []),
    ],
)
def test_the_value_is_canonicalised(raw: object, expected: list[str]) -> None:
    assert Settings(_env_file=None, default_listen_categories=raw).default_listen_categories == expected


# ---- through Admin → Settings and /auth/me ------------------------------------------------


@pytest.fixture
def clean_setting(session: Session):
    yield
    row = session.get(Setting, "default_listen_categories")
    if row is not None:
        session.delete(row)
        session.commit()
    invalidate()


@requires_db
def test_every_visitor_reads_the_default(client: TestClient, archive) -> None:
    body = client.get("/api/auth/me").json()
    assert body["user"] is None
    assert body["default_listen_categories"] == DEFAULT


@requires_db
def test_a_signed_in_reader_reads_it_too(client: TestClient, admin_token: str) -> None:
    body = client.get("/api/auth/me", headers=bearer(admin_token)).json()
    assert "admin" in body["scopes"]
    assert body["default_listen_categories"] == DEFAULT


@requires_db
def test_admin_settings_round_trip(
    client: TestClient, session: Session, admin_token: str, clean_setting
) -> None:
    saved = client.put(
        "/api/admin/settings",
        json={"default_listen_categories": "Law, fire"},
        headers=bearer(admin_token),
    )
    assert saved.status_code == 200, saved.text
    row = next(item for item in saved.json() if item["key"] == "default_listen_categories")
    # Read back as the comma-separated text the form edits, not a Python list's repr.
    assert row["value"] == "law,fire"
    assert row["default_value"] == ",".join(DEFAULT)
    assert row["is_default"] is False
    invalidate()
    assert client.get("/api/auth/me").json()["default_listen_categories"] == ["law", "fire"]

    # `all` switches the default filter off: every category, for everybody.
    client.put("/api/admin/settings", json={"default_listen_categories": "all"}, headers=bearer(admin_token))
    invalidate()
    assert client.get("/api/auth/me").json()["default_listen_categories"] == []

    # Clearing the field removes the override and restores the shipped list.
    client.put("/api/admin/settings", json={"default_listen_categories": ""}, headers=bearer(admin_token))
    invalidate()
    assert client.get("/api/auth/me").json()["default_listen_categories"] == DEFAULT


@requires_db
def test_a_category_must_be_a_plain_word(client: TestClient, admin_token: str, clean_setting) -> None:
    bad = client.put(
        "/api/admin/settings",
        json={"default_listen_categories": "law, fire; drop table"},
        headers=bearer(admin_token),
    )
    assert bad.status_code == 422


@requires_db
def test_auth_me_names_the_deployments_time_zone(client: TestClient) -> None:
    """The web app shows times and cuts Today on it, so a guest is told it too."""
    from app.config import get_settings

    assert client.get("/api/auth/me").json()["tz"] == get_settings().tz
