"""``/calls/facets?dimensions=``: ask for the dimensions you need, and only those."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError

from tests.api.conftest import Archive
from tests.conftest import requires_db

pytestmark = requires_db


def test_facets_default_to_every_dimension(client: TestClient, archive: Archive) -> None:
    body = client.get("/api/calls/facets").json()
    assert body["total"] == len(archive.call_ids)
    assert body["talkgroup"] and body["transcript_status"] and body["hour"]


def test_facets_compute_only_the_dimensions_asked_for(client: TestClient, archive: Archive) -> None:
    body = client.get("/api/calls/facets", params={"dimensions": "talkgroup"}).json()
    assert body["talkgroup"]
    assert sum(b["count"] for b in body["talkgroup"]) >= 1
    for other in ("radio", "agency", "category", "hour", "dow", "transcript_status", "quality", "tag"):
        assert body[other] == [], other
    assert body["incomplete"] is False

    two = client.get("/api/calls/facets", params={"dimensions": "talkgroup,hour"}).json()
    assert two["talkgroup"] and two["hour"] and two["category"] == []


def test_facets_reject_an_unknown_dimension(client: TestClient, archive: Archive) -> None:  # noqa: ARG001
    response = client.get("/api/calls/facets", params={"dimensions": "talkgroup,nope"})
    assert response.status_code == 422
    assert "nope" in response.text


def test_incomplete_reflects_only_the_requested_dimensions(
    client: TestClient, archive: Archive, monkeypatch  # noqa: ANN001, ARG001
) -> None:
    """A dimension nobody asked for cannot time out, so it cannot mark the answer incomplete."""
    from app.services import calls as call_service

    real = call_service.base_call_select

    def slow_tags(f, *columns):  # noqa: ANN001, ANN202
        if any(getattr(c, "name", None) == "tag" for c in columns):
            raise DBAPIError("select", {}, Exception("canceling statement due to statement timeout"))
        return real(f, *columns)

    monkeypatch.setattr(call_service, "base_call_select", slow_tags)
    monkeypatch.setattr(call_service, "_is_timeout", lambda exc: True)
    everything = client.get("/api/calls/facets", params={"q": "zz-everything"}).json()
    assert everything["incomplete"] is True
    talkgroups = client.get("/api/calls/facets", params={"q": "zz-everything", "dimensions": "talkgroup"}).json()
    assert talkgroups["incomplete"] is False
