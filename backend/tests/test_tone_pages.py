"""Tone pages in the database: storing, twins, test pages, alerts, suggestions, the job hook.

The matcher's own rules are in ``tests/test_page_matcher.py``; this file is everything
around it (:mod:`app.services.pages`, the ``page`` alert kind, the audio-pass hook).  All
departments, channels and transcripts are fictional.
"""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import numpy as np
import pytest
import respx
from sqlalchemy import select
from sqlalchemy import text as sql_text

from app.alerts import evaluate
from app.config import Settings
from app.models import AlertRule, Call, CallPage, Notification, System, Talkgroup, TonePlanEntry
from app.services import pages as page_service
from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db

WEBHOOK = "https://hooks.example.test/keyup"
#: A Sunday at 15:00 UTC — 10:00 in America/Winnipeg (CDT), inside the default test window.
SUNDAY_TEST = datetime(2026, 9, 6, 15, 2, tzinfo=UTC)
#: A Tuesday afternoon, outside every window.
WEEKDAY = datetime(2026, 9, 8, 19, 30, tzinfo=UTC)
_paths = itertools.count()


@pytest.fixture
def page_settings(tmp_path):  # noqa: ANN001, ANN201
    return Settings(
        _env_file=None,
        database_url=TEST_DATABASE_URL,
        audio_root=tmp_path,
        tz="America/Winnipeg",
        public_base_url="http://192.0.2.60",
        alert_timeout_s=2.0,
    )


def channel(session, system_name: str, tgid: int, alias: str) -> Talkgroup:  # noqa: ANN001
    system = session.scalars(select(System).where(System.name == system_name)).one_or_none()
    if system is None:
        system = System(name=system_name)
        session.add(system)
        session.flush()
    talkgroup = Talkgroup(system_id=system.id, tgid=tgid, alias=alias)
    session.add(talkgroup)
    session.flush()
    return talkgroup


def two_tone(start: float, a_hz: float, b_hz: float) -> list[dict[str, float]]:
    return [
        {"start_s": start, "end_s": start + 1.0, "hz": a_hz},
        {"start_s": start + 1.05, "end_s": start + 4.05, "hz": b_hz},
    ]


def toned_call(  # noqa: PLR0913
    session,  # noqa: ANN001
    talkgroup: Talkgroup,
    tones: list[dict[str, float]],
    *,
    started: datetime | None = None,
    pattern: str = "two_tone",
    text: str | None = None,
    priority: str | None = None,
) -> Call:
    started = started or datetime.now(UTC) - timedelta(seconds=30)
    call = Call(
        system_id=talkgroup.system_id,
        talkgroup_id=talkgroup.id,
        talkgroup_ids=[talkgroup.tgid],
        recorded_at=started,
        started_at=started,
        started_local=started.replace(tzinfo=None),
        ended_at=started + timedelta(seconds=12),
        duration_s=Decimal("12.000"),
        file_path=f"pages/{next(_paths)}.mp3",
        file_name="call.mp3",
        talkgroup_alias_at_record=talkgroup.alias,
        tone_detected=bool(tones),
        alert=bool(tones),
        audio_meta={"tones": tones, "tone_pattern": pattern if tones else "none"},
        transcript_text=text,
        transcript_status="done" if text else "queued",
        ingest_priority=priority,
    )
    session.add(call)
    session.flush()
    return call


def entry(session, label: str, a_hz: float, b_hz: float | None, **kw: Any) -> TonePlanEntry:  # noqa: ANN001
    kw.setdefault("kind", "two_tone" if b_hz is not None else "single")
    row = TonePlanEntry(label=label, a_hz=a_hz, b_hz=b_hz, **kw)
    session.add(row)
    session.flush()
    return row


@pytest.fixture
def plan(session):  # noqa: ANN001, ANN201
    riverbend = entry(session, "Riverbend FD", 620.0, 850.0)
    station7 = entry(session, "Station 7", 620.0, 750.0)
    warble = entry(session, "All-call", 470.0, 880.0, kind="warble", role="general")
    session.commit()
    return {"riverbend": riverbend, "station7": station7, "warble": warble}


@pytest.fixture
def channels(session):  # noqa: ANN001, ANN201
    p25 = channel(session, "Example P25", 1101, "FIRE DISPATCH")
    vhf = channel(session, "Example VHF", 1, "VHF FIRE PAGE")
    session.commit()
    return p25, vhf


# --------------------------------------------------------------------------------------
# storing
# --------------------------------------------------------------------------------------


def test_record_pages_stores_matched_and_unnamed_pages_in_order(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    p25, _ = channels
    call = toned_call(session, p25, two_tone(0.5, 622, 848) + two_tone(4.9, 660, 600))
    record = page_service.record_pages(session, call, page_settings)
    session.commit()

    rows = session.scalars(select(CallPage).where(CallPage.call_id == call.id).order_by(CallPage.seq)).all()
    assert [r.entry_id for r in rows] == [plan["riverbend"].id, None]
    assert [(r.a_hz, r.b_hz) for r in rows] == [(622.0, 848.0), (660.0, 600.0)]
    assert {r.event_id for r in rows} == {call.id}
    assert rows[0].page_at == call.started_at + timedelta(seconds=0.5)
    assert len(record.matched) == 1 and record.replaced == 0


def test_record_pages_replaces_and_respects_scope(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    p25, vhf = channels
    plan["station7"].system_id = vhf.system_id  # Station 7's pair means something else on P25
    session.commit()
    call = toned_call(session, p25, two_tone(0.5, 620, 750))
    page_service.record_pages(session, call, page_settings)
    again = page_service.record_pages(session, call, page_settings)
    session.commit()
    rows = session.scalars(select(CallPage).where(CallPage.call_id == call.id)).all()
    assert [r.entry_id for r in rows] == [None]
    assert again.replaced == 1


def test_a_disabled_entry_matches_nothing(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    plan["riverbend"].enabled = False
    session.commit()
    call = toned_call(session, channels[0], two_tone(0.5, 620, 850))
    record = page_service.record_pages(session, call, page_settings)
    assert record.matched == []


def test_a_call_with_no_tones_loses_its_rows(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    call = toned_call(session, channels[0], two_tone(0.5, 620, 850))
    page_service.record_pages(session, call, page_settings)
    call.tone_detected = False
    call.audio_meta = {"tones": [], "tone_pattern": "none"}
    record = page_service.record_pages(session, call, page_settings)
    session.commit()
    assert record.rows == [] and record.replaced == 1
    assert session.scalars(select(CallPage)).all() == []


# --------------------------------------------------------------------------------------
# twins
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("p25_first", [True, False])
def test_twins_share_one_event_whichever_arrives_first(  # noqa: ANN001
    session, plan, channels, page_settings, p25_first: bool
) -> None:
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(minutes=1)
    first, second = (p25, vhf) if p25_first else (vhf, p25)
    a = toned_call(session, first, two_tone(0.5, 621, 851), started=at)
    page_service.record_pages(session, a, page_settings)
    session.commit()
    b = toned_call(session, second, two_tone(0.4, 618, 846), started=at + timedelta(seconds=0.2))
    record = page_service.record_pages(session, b, page_settings)
    session.commit()

    assert record.twin_call_id == a.id
    events = {r.event_id for r in session.scalars(select(CallPage))}
    assert events == {a.id}
    assert [t["id"] for t in page_service.twins_of(session, a.id)] == [b.id]
    assert [t["id"] for t in page_service.twins_of(session, b.id)] == [a.id]


def test_unnamed_pairs_are_twins_by_their_tones(session, channels, page_settings) -> None:  # noqa: ANN001
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(minutes=1)
    a = toned_call(session, p25, two_tone(0.5, 690, 750), started=at)
    page_service.record_pages(session, a, page_settings)
    b = toned_call(session, vhf, two_tone(0.5, 684, 755), started=at + timedelta(seconds=1))
    assert page_service.record_pages(session, b, page_settings).event_id == a.id


def test_not_twins_outside_the_window_on_the_same_channel_or_for_another_department(  # noqa: ANN001
    session, plan, channels, page_settings
) -> None:
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(minutes=5)
    a = toned_call(session, p25, two_tone(0.5, 620, 850), started=at)
    page_service.record_pages(session, a, page_settings)
    late = toned_call(session, vhf, two_tone(0.5, 620, 850), started=at + timedelta(seconds=7))
    same_channel = toned_call(session, p25, two_tone(0.5, 620, 850), started=at + timedelta(seconds=1))
    other_dept = toned_call(session, vhf, two_tone(0.5, 620, 750), started=at + timedelta(seconds=1))
    for call in (late, same_channel, other_dept):
        assert page_service.record_pages(session, call, page_settings).twin_call_id is None


def test_the_twin_window_is_a_setting(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    p25, vhf = channels
    wide = page_settings.model_copy(update={"page_twin_window_s": 10.0})
    at = datetime.now(UTC) - timedelta(minutes=5)
    a = toned_call(session, p25, two_tone(0.5, 620, 850), started=at)
    page_service.record_pages(session, a, wide)
    b = toned_call(session, vhf, two_tone(0.5, 620, 850), started=at + timedelta(seconds=7))
    assert page_service.record_pages(session, b, wide).twin_call_id == a.id


# --------------------------------------------------------------------------------------
# test pages
# --------------------------------------------------------------------------------------


def test_parse_test_windows() -> None:
    windows = page_service.parse_test_windows("sun 09:50-10:20, Wednesday 19:00-19:15, junk")
    assert [w[0] for w in windows] == [6, 2]
    assert page_service.parse_test_windows("") == []


def test_in_test_window_reads_local_time() -> None:
    windows = page_service.parse_test_windows("sun 09:50-10:20")
    assert page_service.in_test_window(SUNDAY_TEST, windows, "America/Winnipeg")
    assert not page_service.in_test_window(SUNDAY_TEST, windows, "UTC")
    assert not page_service.in_test_window(WEEKDAY, windows, "America/Winnipeg")


def test_a_page_in_the_test_window_is_a_test(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    call = toned_call(session, channels[0], two_tone(0.5, 620, 850), started=SUNDAY_TEST)
    record = page_service.record_pages(session, call, page_settings)
    assert all(r.is_test for r in record.rows)
    weekday = toned_call(session, channels[0], two_tone(0.5, 620, 850), started=WEEKDAY)
    assert not any(r.is_test for r in page_service.record_pages(session, weekday, page_settings).rows)


def test_a_transcript_saying_pager_test_marks_the_whole_event(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    p25, vhf = channels
    a = toned_call(session, p25, two_tone(0.5, 620, 850), started=WEEKDAY)
    page_service.record_pages(session, a, page_settings)
    b = toned_call(session, vhf, two_tone(0.5, 620, 850), started=WEEKDAY + timedelta(seconds=0.1))
    page_service.record_pages(session, b, page_settings)
    session.commit()

    assert page_service.mark_test_from_transcript(session, a.id, "Riverbend Fire, respond to", page_settings) == 0
    text = "This is the weekly pager test of the county paging system"
    assert page_service.mark_test_from_transcript(session, a.id, text, page_settings) == 2
    session.commit()
    assert all(r.is_test for r in session.scalars(select(CallPage)))


def test_a_broken_test_pattern_marks_nothing(page_settings) -> None:  # noqa: ANN001
    assert not page_service.test_pattern_matches("pager test", "(unclosed")
    assert page_service.test_pattern_matches("PAGER TEST of the system", page_settings.page_test_pattern)


# --------------------------------------------------------------------------------------
# announcing
# --------------------------------------------------------------------------------------


def test_should_announce_only_a_fresh_live_first_page(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    p25 = channels[0]
    live = toned_call(session, p25, two_tone(0.5, 620, 850))
    record = page_service.record_pages(session, live, page_settings)
    assert page_service.should_announce(live, record)
    # a reprocess replaces rows: no second announcement
    assert not page_service.should_announce(live, page_service.record_pages(session, live, page_settings))
    old = toned_call(session, p25, two_tone(0.5, 620, 850), started=datetime.now(UTC) - timedelta(hours=2))
    assert not page_service.should_announce(old, page_service.record_pages(session, old, page_settings))
    backlog = toned_call(session, p25, two_tone(0.5, 620, 850), priority="backlog")
    assert not page_service.should_announce(backlog, page_service.record_pages(session, backlog, page_settings))
    unnamed = toned_call(session, p25, two_tone(0.5, 700, 900))
    assert not page_service.should_announce(unnamed, page_service.record_pages(session, unnamed, page_settings))


# --------------------------------------------------------------------------------------
# the page alert kind
# --------------------------------------------------------------------------------------


def page_rule(session, **filters: Any) -> AlertRule:  # noqa: ANN001
    row = AlertRule(
        name="pages",
        kind="page",
        filters=filters,
        channels=["webhook"],
        channel_config={"webhook": {"url": WEBHOOK}},
        cooldown_seconds=0,
    )
    session.add(row)
    session.commit()
    return row


def paged(session, talkgroup, tones, settings, **kw: Any) -> Call:  # noqa: ANN001
    call = toned_call(session, talkgroup, tones, **kw)
    page_service.record_pages(session, call, settings)
    session.commit()
    return call


@respx.mock
def test_a_page_rule_fires_on_call_paged_with_the_labels_in_the_title(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    page_rule(session)
    call = paged(session, channels[0], two_tone(0.5, 620, 850) + two_tone(4.9, 620, 750), page_settings)

    assert evaluate(session, call.id, event="call.new", settings=page_settings) == []
    written = evaluate(session, call.id, event="call.paged", settings=page_settings)
    assert [n.ok for n in written] == [True]
    assert written[0].subject == "Paged: Riverbend FD, Station 7 — FIRE DISPATCH"
    body = json.loads(route.calls[0].request.content)
    assert [p["label"] for p in body["pages"]] == ["Riverbend FD", "Station 7"]


def test_entry_scope_and_general_tones(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    with respx.mock:
        respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
        only7 = page_rule(session, entry_ids=[plan["station7"].id])
        anything = page_rule(session)
        general = page_rule(session, include_general=True)
        warble_only = [
            {"start_s": 0.2 + i * 0.27, "end_s": 0.45 + i * 0.27, "hz": 470.0 if i % 2 == 0 else 880.0}
            for i in range(8)
        ]
        call = paged(session, channels[0], warble_only, page_settings, pattern="warble")
        fired = {n.rule_id for n in evaluate(session, call.id, event="call.paged", settings=page_settings)}
        assert fired == {general.id}
        call = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings)
        fired = {n.rule_id for n in evaluate(session, call.id, event="call.paged", settings=page_settings)}
        assert fired == {anything.id, general.id}
        assert only7.id not in fired


@respx.mock
def test_skip_tests_holds_back_a_test_page(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    skipping = page_rule(session)
    keeping = page_rule(session, skip_tests=False)
    call = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings, started=SUNDAY_TEST)
    fired = {n.rule_id for n in evaluate(session, call.id, event="call.paged", settings=page_settings)}
    assert fired == {keeping.id}
    assert skipping.id not in fired


@respx.mock
def test_a_rule_fires_once_per_page_event(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule = page_rule(session)
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(minutes=1)
    a = paged(session, vhf, two_tone(0.5, 620, 850), page_settings, started=at)
    assert len(evaluate(session, a.id, event="call.paged", settings=page_settings)) == 1
    b = paged(session, p25, two_tone(0.5, 622, 849), page_settings, started=at + timedelta(seconds=0.1))
    assert evaluate(session, b.id, event="call.paged", settings=page_settings) == []
    assert route.call_count == 1
    assert session.scalars(select(Notification.call_id).where(Notification.rule_id == rule.id)).all() == [a.id]


# --------------------------------------------------------------------------------------
# suggestions
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Riverbend Fire, RFD 2, respond to 100 Main Street", "Riverbend Fire"),
        ("Hill County FD. HCFD 1. Respond to a grass fire", "Hill County FD"),
        ("attention, lakeside  ambulance , medical call", "Lakeside Ambulance"),
        ("Pine Grove Fire and Oak Hollow Fire. Zone 1, alarm", "Pine Grove Fire and Oak Hollow Fire"),
        ("Engine 4 respond to the fire on 3rd street", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_unit_name(text: str | None, name: str | None) -> None:
    assert page_service.extract_unit_name(text) == name


def test_cluster_pairs_folds_neighbouring_buckets() -> None:
    centres = page_service.cluster_pairs([(614, 851), (616, 849), (621, 846), (700, 900)])
    assert centres[(614, 851)] == centres[(616, 849)] == centres[(621, 846)]
    assert centres[(700, 900)] != centres[(614, 851)]


def test_suggest_names_an_unnamed_pair_from_its_transcripts(session, plan, channels) -> None:  # noqa: ANN001
    p25, vhf = channels
    settings = Settings(_env_file=None, database_url=TEST_DATABASE_URL, tz="UTC", page_test_windows="")
    texts = ["Lakeside Fire, LFD 3, respond"] * 4 + ["Lakeside fire. Structure fire", "Hill Fire, respond", None]
    base = datetime.now(UTC) - timedelta(days=2)
    for i, text in enumerate(texts):
        at = base + timedelta(hours=i)
        call = toned_call(session, p25, two_tone(0.5, 690 + (i % 3) * 3, 752 - (i % 2) * 4), started=at, text=text)
        page_service.record_pages(session, call, settings)
        if i == 0:  # its VHF twin, which must not count twice
            twin = toned_call(session, vhf, two_tone(0.5, 690, 752), started=at + timedelta(seconds=0.1), text=text)
            page_service.record_pages(session, twin, settings)
    # a known pair is never suggested
    known = toned_call(session, p25, two_tone(0.5, 620, 850), started=base, text="Riverbend Fire, go")
    page_service.record_pages(session, known, settings)
    session.commit()

    (suggestion,) = page_service.suggest(session, days=30, min_count=5)
    assert suggestion.n == 7
    assert suggestion.named == 6
    assert suggestion.label == "Lakeside Fire"
    assert suggestion.confidence == pytest.approx(5 / 6, abs=0.001)
    assert 689 <= suggestion.a_hz <= 697 and 747 <= suggestion.b_hz <= 753
    assert suggestion.samples and "Lakeside" in suggestion.samples[0]["text"]
    assert page_service.suggest(session, days=30, min_count=8) == []


# --------------------------------------------------------------------------------------
# rematch
# --------------------------------------------------------------------------------------


def test_rematch_applies_a_new_entry_from_stored_tones(session, channels, page_settings) -> None:  # noqa: ANN001
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(days=1)
    a = toned_call(session, p25, two_tone(0.5, 600, 720), started=at)
    b = toned_call(session, vhf, two_tone(0.5, 603, 717), started=at + timedelta(seconds=0.2))
    toned_call(session, p25, [], started=at)  # no tones: never visited
    session.commit()
    first = page_service.rematch(session, page_settings, batch_size=1)
    assert (first["calls"], first["matched"], first["unmatched"], first["batches"]) == (2, 0, 2, 2)
    added = entry(session, "Lakeside FD", 600.0, 720.0)
    session.commit()
    stats = page_service.rematch(session, page_settings, since=at - timedelta(hours=1))
    # both copies are linked to their twin; the event keeps the first-heard call's id
    assert (stats["matched"], stats["twins"]) == (2, 2)
    rows = session.scalars(select(CallPage).order_by(CallPage.call_id)).all()
    assert [r.entry_id for r in rows] == [added.id, added.id]
    assert {r.event_id for r in rows} == {a.id}
    assert b.id in {r.call_id for r in rows}


# --------------------------------------------------------------------------------------
# the audio pass
# --------------------------------------------------------------------------------------


def test_the_audio_pass_stores_the_page_and_announces_it(session, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from app.audioproc import jobs
    from tests.test_audioproc import TestNoSpeechRetention, silence, tone

    settings = Settings(_env_file=None, database_url=TEST_DATABASE_URL, audio_root=tmp_path)
    page = np.concatenate([silence(0.3), tone(625, 1.0), silence(0.05), tone(750, 2.75), silence(0.4)])
    call = TestNoSpeechRetention.seed(session, settings, page)
    entry(session, "Riverbend FD", 625.0, 750.0)
    announced: list[tuple[str, dict]] = []
    monkeypatch.setattr(jobs, "notify", lambda _s, event, payload: announced.append((event, payload)))

    jobs.process_call(session, call, settings)
    session.commit()

    rows = session.scalars(select(CallPage).where(CallPage.call_id == call.id)).all()
    assert [r.kind for r in rows] == ["two_tone"]
    assert rows[0].entry_id is not None
    assert announced == [
        ("call.paged", {"id": call.id, "event_id": call.id, "twin_call_id": None, "entry_ids": [rows[0].entry_id]})
    ]


@pytest.mark.parametrize("failures", [1, 2])
def test_a_failed_page_step_is_retried_once_and_then_reported(  # noqa: ANN001
    session, tmp_path, monkeypatch, failures
) -> None:
    """A page nobody hears about must not be a line in a log alone."""
    from app.audioproc import jobs
    from app.models import ActivityEvent
    from tests.test_audioproc import TestNoSpeechRetention, silence, tone

    settings = Settings(_env_file=None, database_url=TEST_DATABASE_URL, audio_root=tmp_path)
    page = np.concatenate([silence(0.3), tone(625, 1.0), silence(0.05), tone(750, 2.75), silence(0.4)])
    call = TestNoSpeechRetention.seed(session, settings, page)
    entry(session, "Riverbend FD", 625.0, 750.0)
    announced: list[str] = []
    monkeypatch.setattr(jobs, "notify", lambda _s, event, _payload: announced.append(event))
    real, tries = page_service.record_pages, []

    def flaky(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        tries.append(1)
        if len(tries) <= failures:
            raise RuntimeError("injected")
        return real(*args, **kwargs)

    monkeypatch.setattr(jobs.page_service, "record_pages", flaky)
    jobs.process_call(session, call, settings)
    session.commit()

    assert len(tries) == 2
    assert call.processed_path is not None, "the audio pass itself is not lost"
    errors = session.scalars(select(ActivityEvent).where(ActivityEvent.kind == "page.failed")).all()
    if failures == 1:
        assert announced == ["call.paged"]
        assert errors == []
    else:
        assert announced == []
        assert [(e.level, e.call_id) for e in errors] == [("error", call.id)]


def _subscribe(session, events: str = "call.paged") -> None:  # noqa: ANN001
    """Turn the outbound webhook on the way an operator does — through the settings table."""
    from app import runtime_settings
    from app.models import Setting

    for key, value in (("webhook_url", WEBHOOK), ("webhook_events", events), ("webhook_secret", "s")):
        session.merge(Setting(key=key, value=value))
    session.commit()
    runtime_settings.invalidate()


def _queued(session, event: str = "call.paged") -> list[dict[str, Any]]:  # noqa: ANN001
    from app.models import WebhookDelivery

    rows = session.scalars(
        select(WebhookDelivery).where(WebhookDelivery.event == event).order_by(WebhookDelivery.id)
    ).all()
    return [row.payload for row in rows]


def _audio_page(session, tmp_path, monkeypatch):  # noqa: ANN001, ANN202
    from app.audioproc import jobs
    from tests.test_audioproc import TestNoSpeechRetention, silence, tone

    settings = Settings(_env_file=None, database_url=TEST_DATABASE_URL, audio_root=tmp_path)
    page = np.concatenate([silence(0.3), tone(625, 1.0), silence(0.05), tone(750, 2.75), silence(0.4)])
    call = TestNoSpeechRetention.seed(session, settings, page)
    riverbend = entry(session, "Riverbend FD", 625.0, 750.0)
    monkeypatch.setattr(jobs, "notify", lambda *_a, **_k: None)
    return jobs, settings, call, riverbend


def test_the_audio_pass_queues_a_call_paged_webhook(session, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    jobs, settings, call, riverbend = _audio_page(session, tmp_path, monkeypatch)
    _subscribe(session)

    jobs.process_call(session, call, settings)
    session.commit()

    [body] = _queued(session)
    assert body["event"] == "call.paged"
    assert body["call"]["id"] == call.id
    assert body["call"]["tone_detected"] is True
    [page] = body["call"]["pages"]
    assert page["entry_id"] == riverbend.id
    assert page["label"] == "Riverbend FD"
    assert page["kind"] == "two_tone"
    assert page["is_test"] is False
    assert page["event_id"] == call.id
    assert isinstance(page["page_at"], str)  # ISO 8601, as everything else on the wire
    assert body["page"] == {
        "event_id": call.id,
        "twin_call_id": None,
        "new_entry_ids": [riverbend.id],
        "is_test": False,
    }


def test_no_call_paged_webhook_unless_subscribed(session, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    jobs, settings, call, _ = _audio_page(session, tmp_path, monkeypatch)
    _subscribe(session, events="call.stored")

    jobs.process_call(session, call, settings)
    session.commit()

    assert _queued(session) == []


def test_a_reprocess_does_not_queue_a_second_call_paged(session, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    jobs, settings, call, _ = _audio_page(session, tmp_path, monkeypatch)
    _subscribe(session)

    jobs.process_call(session, call, settings)
    session.commit()
    jobs.process_call(session, call, settings)
    session.commit()

    assert len(_queued(session)) == 1


def test_call_paged_names_the_twin_it_shares_an_event_with(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    """Each copy of a page is its own delivery; ``page.event_id`` is what a consumer dedupes on."""
    from app import webhooks

    _subscribe(session)
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(seconds=40)
    first = paged(session, p25, two_tone(0.5, 620, 850), page_settings, started=at)
    second = toned_call(session, vhf, two_tone(0.4, 621, 851), started=at + timedelta(seconds=1))
    record = page_service.record_pages(session, second, page_settings)
    assert page_service.should_announce(second, record)
    webhooks.enqueue_page_event(session, second.id, record)
    session.commit()

    [body] = _queued(session)
    assert body["page"]["event_id"] == first.id
    assert body["page"]["twin_call_id"] == first.id
    assert body["call"]["pages"][0]["event_id"] == first.id


def test_a_late_pager_test_mark_rides_on_call_transcribed(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    """``is_test`` set from the transcript arrives on the next call event's ``pages``."""
    from app import webhooks

    _subscribe(session, events="call.transcribed")
    call = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings, started=WEEKDAY)
    call.transcript_text = "this is the weekly pager test"
    page_service.mark_test_from_transcript(session, call.id, call.transcript_text, page_settings)
    webhooks.enqueue_call_event(session, "call.transcribed", call.id)
    session.commit()

    [body] = _queued(session, "call.transcribed")
    assert [p["is_test"] for p in body["call"]["pages"]] == [True]


# --------------------------------------------------------------------------------------
# the transcription worker
# --------------------------------------------------------------------------------------


def test_a_pager_test_transcript_marks_the_page_when_it_lands(session, settings, tmp_path) -> None:  # noqa: ANN001
    from app.db import SessionLocal
    from app.stt.types import Quality, QualityAssessment
    from app.stt.worker import SttWorker
    from tests.test_stt_worker import FakeRouter, make_result, seed_call

    call, _ = seed_call(session, root=tmp_path)
    call.tone_detected = True
    call.audio_meta = {"tones": two_tone(0.5, 620, 850), "tone_pattern": "two_tone"}
    entry(session, "Riverbend FD", 620.0, 850.0)
    page_service.record_pages(session, call, settings.model_copy(update={"page_test_windows": ""}))
    session.commit()
    assert [r.is_test for r in session.scalars(select(CallPage))] == [False]
    worker = SttWorker(
        router=FakeRouter(make_result()), settings=settings, session_factory=SessionLocal,
        worker_name="test-worker", audio_root=tmp_path,
    )  # fmt: skip
    text = "This is the weekly pager test of the county paging system."
    quality = QualityAssessment(quality=Quality.GOOD, reasons=[], cleaned_text=text)
    worker.complete(worker.claim(), make_result(text), quality)

    session.expire_all()
    assert [r.is_test for r in session.scalars(select(CallPage))] == [True]


# --------------------------------------------------------------------------------------
# review fixes
# --------------------------------------------------------------------------------------


@respx.mock
def test_a_reconcile_swap_keeps_the_event_and_fires_once(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    """Copy A announced and alerted; copy B then takes the primary row and gets its own pass."""
    from app.api.tone_plan import _stats

    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    page_rule(session)
    p25 = channels[0]
    at = datetime.now(UTC) - timedelta(minutes=1)
    loser = paged(session, p25, two_tone(0.5, 620, 850), page_settings, started=at)
    assert len(evaluate(session, loser.id, event="call.paged", settings=page_settings)) == 1

    winner = toned_call(session, p25, two_tone(0.45, 621, 849), started=at + timedelta(seconds=0.05))
    loser.duplicate_of = winner.id  # what reconcile._swap leaves behind
    session.flush()
    record = page_service.record_pages(session, winner, page_settings)
    session.commit()

    assert record.event_id == loser.id
    assert record.inherited_entries == {plan["riverbend"].id}
    assert not page_service.should_announce(winner, record)
    assert evaluate(session, winner.id, event="call.paged", settings=page_settings) == []
    assert route.call_count == 1
    # the two copies are one transmission: counted once, and only on the primary
    assert _stats(session)[plan["riverbend"].id][0] == 1


def test_a_swap_winner_that_hears_more_announces_only_the_new_department(  # noqa: ANN001
    session, plan, channels, page_settings
) -> None:
    p25 = channels[0]
    at = datetime.now(UTC) - timedelta(minutes=1)
    loser = paged(session, p25, two_tone(0.5, 620, 850), page_settings, started=at)
    winner = toned_call(
        session, p25, two_tone(0.5, 620, 850) + two_tone(4.9, 620, 750), started=at + timedelta(seconds=0.05)
    )
    loser.duplicate_of = winner.id
    session.flush()
    record = page_service.record_pages(session, winner, page_settings)
    assert page_service.should_announce(winner, record)
    assert record.new_entries == {plan["station7"].id}


@respx.mock
def test_a_failed_delivery_on_one_copy_lets_the_twin_try_again(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    respx.post(WEBHOOK).mock(side_effect=[httpx.Response(500), httpx.Response(200)])
    page_rule(session)
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(minutes=1)
    a = paged(session, vhf, two_tone(0.5, 620, 850), page_settings, started=at)
    assert [n.ok for n in evaluate(session, a.id, event="call.paged", settings=page_settings)] == [False]
    b = paged(session, p25, two_tone(0.5, 620, 850), page_settings, started=at + timedelta(seconds=0.1))
    assert [n.ok for n in evaluate(session, b.id, event="call.paged", settings=page_settings)] == [True]


@respx.mock
def test_a_twin_alerts_only_for_departments_its_sibling_did_not(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    page_rule(session)
    p25, vhf = channels
    at = datetime.now(UTC) - timedelta(minutes=1)
    a = paged(session, vhf, two_tone(0.5, 620, 850), page_settings, started=at)
    evaluate(session, a.id, event="call.paged", settings=page_settings)
    b = paged(
        session, p25, two_tone(0.5, 620, 850) + two_tone(4.9, 620, 750), page_settings,
        started=at + timedelta(seconds=0.1),
    )  # fmt: skip
    (sent,) = evaluate(session, b.id, event="call.paged", settings=page_settings)
    assert sent.subject == "Paged: Station 7 — FIRE DISPATCH"


def test_a_test_window_can_cross_midnight() -> None:
    windows = page_service.parse_test_windows("sat 23:50-00:10")
    zone = "America/Winnipeg"
    saturday_late = datetime(2026, 9, 6, 4, 55, tzinfo=UTC)  # Sat 23:55 CDT
    sunday_early = datetime(2026, 9, 6, 5, 5, tzinfo=UTC)  # Sun 00:05 CDT
    sunday_later = datetime(2026, 9, 6, 5, 15, tzinfo=UTC)  # Sun 00:15 CDT
    friday_late = datetime(2026, 9, 5, 4, 55, tzinfo=UTC)  # Fri 23:55 CDT
    assert page_service.in_test_window(saturday_late, windows, zone)
    assert page_service.in_test_window(sunday_early, windows, zone)
    assert not page_service.in_test_window(sunday_later, windows, zone)
    assert not page_service.in_test_window(friday_late, windows, zone)


def test_a_second_rematch_is_refused_while_one_runs(session, page_settings) -> None:  # noqa: ANN001
    from sqlalchemy import func

    from app.db import engine

    with engine.connect() as other:
        assert other.execute(select(func.pg_try_advisory_lock(page_service.PAGE_REMATCH_LOCK_CLASS, 0))).scalar()
        with pytest.raises(page_service.RematchBusy):
            page_service.rematch(session, page_settings)
        other.execute(select(func.pg_advisory_unlock(page_service.PAGE_REMATCH_LOCK_CLASS, 0)))
    assert page_service.rematch(session, page_settings)["calls"] == 0


def test_rematch_reads_the_partial_index_and_commits_per_call(session, plan, channels, page_settings) -> None:  # noqa: ANN001
    from sqlalchemy import event

    from app.db import engine

    for i in range(3):
        toned_call(session, channels[0], two_tone(0.5, 620, 850), started=WEEKDAY + timedelta(minutes=i))
    session.commit()
    statements: list[str] = []
    commits: list[int] = []

    def seen(conn, cursor, statement, *args) -> None:  # noqa: ANN001, ANN002, ARG001
        statements.append(" ".join(statement.lower().split()))

    def committed(conn) -> None:  # noqa: ANN001
        commits.append(1)

    event.listen(engine, "before_cursor_execute", seen)
    event.listen(engine, "commit", committed)
    try:
        stats = page_service.rematch(session, page_settings, batch_size=500)
    finally:
        event.remove(engine, "before_cursor_execute", seen)
        event.remove(engine, "commit", committed)
    assert (stats["calls"], stats["batches"]) == (3, 1)
    selection = next(s for s in statements if s.startswith("select calls.id") and "tone_detected" in s)
    assert "where calls.tone_detected and" in selection
    assert "is true" not in selection
    assert len(commits) >= 3


def test_a_fault_in_the_page_step_costs_the_pages_not_the_pass(session, tmp_path, monkeypatch) -> None:  # noqa: ANN001
    from app.audioproc import jobs
    from tests.test_audioproc import TestNoSpeechRetention, silence, tone

    settings = Settings(_env_file=None, database_url=TEST_DATABASE_URL, audio_root=tmp_path)
    page = np.concatenate([silence(0.3), tone(625, 1.0), silence(0.05), tone(750, 2.75), silence(0.4)])
    call = TestNoSpeechRetention.seed(session, settings, page)
    entry(session, "Riverbend FD", 625.0, 750.0)
    announced: list[str] = []
    monkeypatch.setattr(jobs, "notify", lambda _s, event, payload: announced.append(event))
    real = page_service.record_pages

    def broken(session_, call_, settings_, **kw):  # noqa: ANN001, ANN003, ANN202
        real(session_, call_, settings_, **kw)
        # a database error inside the savepoint: the transaction must survive it
        session_.execute(sql_text("SELECT 1 / 0"))

    monkeypatch.setattr(jobs.page_service, "record_pages", broken)
    meta = jobs.process_call(session, call, settings)
    session.commit()

    assert meta["tone_pattern"] == "two_tone"
    session.expire_all()
    stored = session.get(Call, call.id)
    assert stored.tone_detected and stored.processed_path
    assert session.scalars(select(CallPage)).all() == []
    assert announced == []
