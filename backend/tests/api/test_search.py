"""Full-text search: ranking, highlights and suggestions (§4.3)."""

from __future__ import annotations

from tests.conftest import requires_db

pytestmark = requires_db


def test_search_ranks_and_highlights(client, archive) -> None:
    response = client.get("/api/search", params={"q": "structure fire"})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    hit = body["items"][0]
    assert hit["call"]["id"] == archive.transcribed_id
    assert hit["rank"] > 0
    assert "<mark>" in hit["highlight"]
    assert "fire" in hit["highlight"].lower()
    assert response.headers["X-Total-Count"] == "1"


def test_search_understands_websearch_syntax(client, archive) -> None:
    assert client.get("/api/search", params={"q": '"heavy smoke"'}).json()["total"] == 1
    assert client.get("/api/search", params={"q": '"smoke heavy"'}).json()["total"] == 0
    assert client.get("/api/search", params={"q": "fire -Cherry"}).json()["total"] == 0
    assert client.get("/api/search", params={"q": "fire or nonexistentword"}).json()["total"] >= 1


def test_search_matches_the_recorded_alias_when_there_is_no_transcript(client, archive) -> None:
    """An untranscribed call is still findable by the channel it was on, and says so."""
    hits = client.get("/api/search", params={"q": "EVENT"}).json()["items"]
    assert hits
    assert any(h["call"]["transcript_text"] is None for h in hits)
    assert any("<mark>" in h["highlight"] for h in hits)


def test_search_accepts_the_call_filters(client, archive) -> None:
    both = client.get("/api/search", params={"q": "fire"}).json()["total"]
    narrowed = client.get(
        "/api/search", params={"q": "fire", "talkgroup": 1421}
    ).json()["total"]
    assert narrowed < both


def test_search_returns_facets_unless_asked_not_to(client, archive) -> None:
    with_facets = client.get("/api/search", params={"q": "fire"}).json()
    assert with_facets["facets"]["total"] == with_facets["total"]
    without = client.get("/api/search", params={"q": "fire", "facets": False}).json()
    assert without["facets"]["total"] == 0


def test_search_without_a_query_is_a_plain_list(client, archive) -> None:
    body = client.get("/api/search").json()
    assert body["total"] == len(archive.call_ids)
    assert body["items"][0]["highlight"] == ""


def test_suggest_offers_aliases_and_units(client, archive) -> None:
    suggestions = client.get("/api/search/suggest", params={"q": "EVENT"}).json()
    assert any(s["kind"] == "talkgroup" and "EVENT" in s["value"] for s in suggestions)

    units = client.get("/api/search/suggest", params={"q": "E1"}).json()
    assert any(s["kind"] == "unit" and s["value"] == "E1" for s in units)


def test_suggest_includes_user_tags(client, archive, write_token) -> None:
    client.patch(
        f"/api/calls/{archive.call_ids[0]}",
        json={"tags": ["hazmat"]},
        headers={"Authorization": f"Bearer {write_token}"},
    )
    suggestions = client.get("/api/search/suggest", params={"q": "hazm"}).json()
    assert any(s["kind"] == "tag" and s["value"] == "hazmat" for s in suggestions)


def test_search_pages_by_offset_in_rank_order(client, archive) -> None:
    """The Search page scrolls with ``page``: consecutive pages never repeat a call."""
    whole = client.get("/api/search", params={"q": "EVENT", "facets": False}).json()
    assert whole["total"] >= 2
    seen: list[int] = []
    for page in range(1, whole["total"] + 1):
        body = client.get(
            "/api/search", params={"q": "EVENT", "facets": False, "page": page, "page_size": 1}
        ).json()
        assert body["page"] == page
        seen.extend(hit["call"]["id"] for hit in body["items"])
    assert seen == [hit["call"]["id"] for hit in whole["items"]][: len(seen)]
    assert len(seen) == len(set(seen)) == whole["total"]


def test_search_says_when_its_total_is_capped(client, archive, monkeypatch) -> None:  # noqa: ANN001
    from app.api import filters
    from app.services import calls as call_service

    body = client.get("/api/search", params={"q": "EVENT", "facets": False}).json()
    assert body["total_capped"] is False
    monkeypatch.setattr(
        call_service, "capped_count", lambda session, f: filters.capped_count(session, f, cap=1)
    )
    capped = client.get("/api/search", params={"q": "EVENT", "facets": False}).json()
    assert capped["total"] == 1
    assert capped["total_capped"] is True


def _search_ids(client, **params) -> list[int]:  # noqa: ANN001, ANN003
    body = client.get("/api/search", params={"q": "EVENT", "facets": False, **params}).json()
    return [hit["call"]["id"] for hit in body["items"]]


def test_search_orders_by_time_when_asked(client, archive, session) -> None:
    """``order`` replaces the rank; the hits, their ranks and highlights are the same."""
    from app.models import Call

    best = client.get("/api/search", params={"q": "EVENT", "facets": False}).json()
    newest = client.get("/api/search", params={"q": "EVENT", "facets": False, "order": "newest"}).json()
    assert newest["total"] == best["total"] >= 3
    times = [hit["call"]["started_at"] for hit in newest["items"]]
    assert times == sorted(times, reverse=True)
    assert all(hit["rank"] > 0 and "<mark>" in hit["highlight"] for hit in newest["items"])
    ids = [hit["call"]["id"] for hit in newest["items"]]
    assert _search_ids(client, order="oldest") == ids[::-1]
    assert _search_ids(client, order="best") == _search_ids(client)

    # Two calls in the same instant keep one order, id breaking the tie both ways.
    first, second = session.get(Call, ids[0]), session.get(Call, ids[1])
    second.started_at = first.started_at
    session.commit()
    tied = sorted(ids[:2])
    assert _search_ids(client, order="newest")[:2] == tied[::-1]
    assert _search_ids(client, order="oldest")[-2:] == tied


def test_search_order_is_validated(client, archive) -> None:
    assert client.get("/api/search", params={"q": "EVENT", "order": "loudest"}).status_code == 422


def test_search_order_applies_without_a_query(client, archive) -> None:
    oldest = client.get("/api/search", params={"order": "oldest", "facets": False}).json()
    times = [hit["call"]["started_at"] for hit in oldest["items"]]
    assert times == sorted(times)


def test_a_time_ordered_search_pages_by_cursor_past_an_arrival(client, archive, session) -> None:
    """An arrival between two pages neither repeats a hit nor hides one."""
    from app.models import Call

    whole = _search_ids(client, order="newest")
    page = client.get(
        "/api/search", params={"q": "EVENT", "facets": False, "order": "newest", "page_size": 1}
    ).json()
    seen = [hit["call"]["id"] for hit in page["items"]]
    # The oldest hit moves to the top, as a call arriving mid-scroll would land there.
    late = session.get(Call, whole[-1])
    newest = session.get(Call, whole[0])
    late.started_at = newest.started_at.replace(year=newest.started_at.year + 1)
    session.commit()
    while page["next_cursor"]:
        page = client.get(
            "/api/search",
            params={
                "q": "EVENT",
                "facets": False,
                "order": "newest",
                "page_size": 1,
                "cursor": page["next_cursor"],
            },
        ).json()
        seen.extend(hit["call"]["id"] for hit in page["items"])
    assert seen == whole[:-1]


def test_a_ranked_search_has_no_cursor(client, archive) -> None:
    ranked = client.get("/api/search", params={"q": "EVENT", "facets": False, "page_size": 1}).json()
    assert ranked["next_cursor"] is None
    cursor = client.get(
        "/api/search", params={"q": "EVENT", "facets": False, "page_size": 1, "order": "newest"}
    ).json()["next_cursor"]
    # Ignored, as it always has been: a rank has no keyset to continue from.
    again = client.get(
        "/api/search", params={"q": "EVENT", "facets": False, "page_size": 1, "cursor": cursor}
    ).json()
    assert again["items"] == ranked["items"]


def test_a_rare_word_in_time_order_is_not_found_by_walking_the_archive(session, archive) -> None:
    """A few matches are sorted from the text index; only a capped count walks by time."""
    from app.api.filters import CallFilters
    from app.services.calls import search_page_select

    def sql(capped: bool) -> str:
        stmt = search_page_select(CallFilters(q="EVENT", sort="-started_at"), capped=capped)
        return str(stmt).upper()

    assert "MATERIALIZED" in sql(False)
    assert "MATERIALIZED" not in sql(True)


def _cap_the_count(monkeypatch, cap: int = 1) -> None:  # noqa: ANN001
    from app.api import filters
    from app.services import calls as call_service

    monkeypatch.setattr(
        call_service, "capped_count", lambda session, f: filters.capped_count(session, f, cap=cap)
    )


def test_a_common_word_in_time_order_pages_the_same(client, archive, monkeypatch) -> None:
    """Past the counting cap the page is read by walking time; it must be the same list."""
    newest = _search_ids(client, order="newest")
    oldest = _search_ids(client, order="oldest")
    assert len(newest) >= 3
    _cap_the_count(monkeypatch)
    assert _search_ids(client, order="newest") == newest
    assert _search_ids(client, order="oldest") == oldest
    seen: list[int] = []
    params = {"q": "EVENT", "facets": False, "order": "newest", "page_size": 1}
    body = client.get("/api/search", params=params).json()
    while True:
        assert body["total_capped"] is True
        seen.extend(hit["call"]["id"] for hit in body["items"])
        if not body["next_cursor"]:
            break
        body = client.get("/api/search", params={**params, "cursor": body["next_cursor"]}).json()
    assert seen == newest
    assert _search_ids(client, order="newest", page=2, page_size=1) == newest[1:2]


def test_a_time_ordered_search_that_runs_too_long_says_what_to_do(client, archive, monkeypatch) -> None:
    """A common word used only at the far end of the archive is a long walk; it is cut short."""
    from sqlalchemy import literal_column

    from app.services import calls as call_service

    _cap_the_count(monkeypatch)
    real = call_service.search_page_select
    monkeypatch.setattr(
        call_service,
        "search_page_select",
        lambda f, **kw: real(f, **kw).where(literal_column("pg_sleep(0.05)::text IS NOT NULL")),
    )
    monkeypatch.setattr(call_service, "TIME_ORDER_TIMEOUT", "20ms")
    params = {"q": "EVENT", "order": "newest", "facets": False}
    response = client.get("/api/search", params=params)
    assert response.status_code == 422
    assert "shorter date range" in response.json()["detail"]
    # The rank does not walk, and the timeout did not ride the connection to the next caller.
    assert client.get("/api/search", params={"q": "EVENT", "facets": False}).status_code == 200
    monkeypatch.undo()
    assert client.get("/api/search", params=params).status_code == 200


def test_the_time_order_timeout_ends_with_its_query(session, archive) -> None:
    from sqlalchemy import text

    from app.api.filters import CallFilters, PageParams
    from app.services.calls import search_calls

    session.execute(text("SET LOCAL statement_timeout = '47s'"))
    search_calls(session, CallFilters(q="EVENT"), PageParams(1, 10), by_time=True)
    assert session.scalar(text("SHOW statement_timeout")) == "47s"


def test_a_cursor_page_without_a_query_still_counts(client, archive) -> None:
    params = {"order": "newest", "facets": False, "page_size": 2}
    first = client.get("/api/search", params=params)
    later = client.get("/api/search", params={**params, "cursor": first.json()["next_cursor"]})
    assert later.json()["total"] == first.json()["total"] == len(archive.call_ids)
    assert later.headers["X-Total-Count"] == first.headers["X-Total-Count"]
