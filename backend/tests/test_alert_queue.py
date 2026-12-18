"""Alerts are driven from the database: the event queue, the retries, and once-only delivery.

The bus (``NOTIFY``) only wakes the evaluator.  Every test here raises its event with nobody
listening, which is what a worker restart or a dropped LISTEN connection looks like.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select, update

from app import alerts
from app.alerts import INTERRUPTED, RETRY_DELAYS, evaluate, run_due
from app.db import notify
from app.models import AlertEvent, Call, Notification
from tests.conftest import requires_db
from tests.test_alerts import (  # noqa: F401 - alert_settings is a fixture
    WEBHOOK,
    alert_settings,
    rule,
    seed_call,
)
from tests.test_tone_pages import (  # noqa: F401 - plan, channels and page_settings are fixtures
    channels,
    page_rule,
    page_settings,
    paged,
    plan,
    two_tone,
)

pytestmark = requires_db


def queued(session) -> int:  # noqa: ANN001
    return session.scalar(select(func.count()).select_from(AlertEvent))


def rows(session) -> list[Notification]:  # noqa: ANN001
    session.expire_all()
    return list(session.scalars(select(Notification).order_by(Notification.id)))


def announce(session, event: str, call: Call, **payload) -> None:  # noqa: ANN001, ANN003
    notify(session, event, {"id": call.id, **payload})
    session.commit()


# --------------------------------------------------------------------------------------
# nothing is lost
# --------------------------------------------------------------------------------------


@respx.mock
def test_a_keyword_alert_raised_while_nobody_listened_still_fires(session, alert_settings) -> None:  # noqa: ANN001, F811
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="structure fire", cooldown_seconds=0)
    call = seed_call(session, text="working structure fire")
    announce(session, "call.transcribed", call)
    assert not route.called

    assert run_due(session, alert_settings) == {"events": 1, "sent": 1, "failed": 0}
    assert route.call_count == 1
    assert queued(session) == 0
    assert run_due(session, alert_settings) == {"events": 0, "sent": 0, "failed": 0}
    assert route.call_count == 1


@respx.mock
def test_a_page_raised_while_nobody_listened_still_fires(  # noqa: ANN001, F811
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    page_rule(session)
    call = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings)
    announce(session, "call.paged", call)
    assert run_due(session, page_settings)["sent"] == 1
    assert route.call_count == 1
    assert rows(session)[0].subject.startswith("Paged: ")


def test_the_event_is_queued_with_the_work_that_raised_it(session, alert_settings) -> None:  # noqa: ANN001, F811
    rule(session, kind="keyword", pattern="fire")
    call = seed_call(session, text="fire")
    notify(session, "call.transcribed", {"id": call.id})
    session.rollback()
    assert queued(session) == 0


def test_only_events_a_rule_could_fire_on_are_queued(session) -> None:  # noqa: ANN001
    call = seed_call(session, text="fire")
    announce(session, "call.transcribed", call)
    assert queued(session) == 0  # no rules at all
    rule(session, kind="keyword", pattern="fire")
    rule(session, kind="talkgroup", pattern="1101", enabled=False)
    announce(session, "call.new", call)
    announce(session, "call.updated", call)
    assert queued(session) == 0
    rule(session, kind="talkgroup", pattern="1101")
    announce(session, "call.new", call, duplicate=True)
    announce(session, "call.new", call, ingest_priority="backlog")
    assert queued(session) == 0
    announce(session, "call.new", call, duplicate=False, ingest_priority=None)
    announce(session, "call.transcribed", call)
    assert queued(session) == 2


def test_nothing_from_before_the_queue_existed_is_alerted_on(session, alert_settings) -> None:  # noqa: ANN001, F811
    """The first start after the upgrade: transcribed calls, rules, an old failure, no queue."""
    row = rule(session, kind="keyword", pattern="fire")
    call = seed_call(session, text="fire")
    session.add(Notification(rule_id=row.id, call_id=call.id, channel="webhook", ok=False, error="HTTP 500"))
    session.commit()
    assert run_due(session, alert_settings) == {"events": 0, "sent": 0, "failed": 0}


# --------------------------------------------------------------------------------------
# a failed delivery is retried, a few times, in its own row
# --------------------------------------------------------------------------------------


@respx.mock
def test_a_failed_delivery_is_retried_until_it_is_accepted(session, alert_settings) -> None:  # noqa: ANN001, F811
    route = respx.post(WEBHOOK)
    route.side_effect = [httpx.Response(500), httpx.ConnectTimeout("slow"), httpx.Response(200)]
    rule(session, kind="keyword", pattern="fire", cooldown_seconds=300)
    call = seed_call(session, text="structure fire")
    announce(session, "call.transcribed", call)

    now = datetime.now(UTC)
    assert run_due(session, alert_settings, now=now)["failed"] == 1
    assert run_due(session, alert_settings, now=now + timedelta(seconds=5))["failed"] == 0  # not due yet
    now += RETRY_DELAYS[0]
    assert run_due(session, alert_settings, now=now)["failed"] == 1
    now += RETRY_DELAYS[1]
    assert run_due(session, alert_settings, now=now)["sent"] == 1  # the cooldown is not asked again
    (row,) = rows(session)
    assert (row.ok, row.error, row.attempts, row.next_at) == (True, None, 3, None)
    assert run_due(session, alert_settings, now=now + timedelta(hours=1))["sent"] == 0
    assert route.call_count == 3


@respx.mock
def test_the_retries_end(session, alert_settings) -> None:  # noqa: ANN001, F811
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(500))
    rule(session, kind="keyword", pattern="fire")
    announce(session, "call.transcribed", seed_call(session, text="fire"))
    now = datetime.now(UTC)
    for delay in (timedelta(0), *RETRY_DELAYS, timedelta(minutes=30)):
        now += delay
        run_due(session, alert_settings, now=now)
    (row,) = rows(session)
    assert route.call_count == row.attempts == len(RETRY_DELAYS) + 1
    assert (row.ok, row.next_at) == (False, None)
    assert "500" in row.error


@respx.mock
def test_one_failing_channel_does_not_resend_the_other(session, alert_settings) -> None:  # noqa: ANN001, F811
    hook = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    ntfy = respx.post("https://ntfy.example.test/dispatch")
    ntfy.side_effect = [httpx.Response(503), httpx.Response(200)]
    rule(
        session, kind="keyword", pattern="fire", channels=["webhook", "ntfy"],
        channel_config={"webhook": {"url": WEBHOOK}, "ntfy": {"topic": "dispatch"}},
    )  # fmt: skip
    announce(session, "call.transcribed", seed_call(session, text="fire"))
    now = datetime.now(UTC)
    run_due(session, alert_settings, now=now)
    run_due(session, alert_settings, now=now + RETRY_DELAYS[0])
    assert (hook.call_count, ntfy.call_count) == (1, 2)
    assert [r.ok for r in rows(session)] == [True, True]


def test_a_channel_with_no_address_is_not_retried(session, alert_settings) -> None:  # noqa: ANN001, F811
    rule(session, kind="keyword", pattern="fire", channel_config={})
    announce(session, "call.transcribed", seed_call(session, text="fire"))
    run_due(session, alert_settings)
    (row,) = rows(session)
    assert (row.ok, row.next_at) == (False, None)


@respx.mock
def test_a_retry_is_dropped_when_the_rule_is_switched_off_or_the_alert_is_old(  # noqa: ANN001
    session, alert_settings  # noqa: F811
) -> None:
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(500))
    off = rule(session, kind="keyword", pattern="fire")
    rule(session, kind="keyword", pattern="fire")
    announce(session, "call.transcribed", seed_call(session, text="fire"))
    now = datetime.now(UTC)
    run_due(session, alert_settings, now=now)
    off.enabled = False
    gone = rule(session, kind="keyword", pattern="never")
    for _ in range(2):
        session.add(Notification(rule_id=gone.id, channel="webhook", ok=False, attempts=1, next_at=now))
    session.commit()
    session.delete(gone)  # sets rule_id to NULL on its rows
    session.commit()
    # the worker was down for an hour with both retries due
    run_due(session, alert_settings, now=now + timedelta(hours=1))
    assert route.call_count == 2
    first, second, *orphans = rows(session)
    assert [(r.rule_id, r.severity, r.next_at) for r in orphans] == [(None, "skipped", None)] * 2
    assert (first.severity, first.next_at) == ("skipped", None)
    assert second.error.startswith("gave up") and second.next_at is None


# --------------------------------------------------------------------------------------
# never twice
# --------------------------------------------------------------------------------------


@respx.mock
def test_a_send_the_process_did_not_survive_is_not_repeated(  # noqa: ANN001
    session, alert_settings, monkeypatch  # noqa: F811
) -> None:
    class Killed(BaseException):
        pass

    def killed(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        raise Killed

    rule(session, kind="keyword", pattern="fire")
    call = seed_call(session, text="fire")
    announce(session, "call.transcribed", call)
    monkeypatch.setattr(alerts, "deliver", killed)
    with pytest.raises(Killed):
        run_due(session, alert_settings)
    session.rollback()
    monkeypatch.undo()

    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    assert run_due(session, alert_settings, now=datetime.now(UTC) + timedelta(minutes=5))["sent"] == 0
    announce(session, "call.transcribed", call)
    run_due(session, alert_settings)
    assert not route.called
    (row,) = rows(session)
    assert (row.ok, row.error) == (False, INTERRUPTED)


@respx.mock
def test_a_process_that_dies_before_sending_leaves_the_delivery_due(  # noqa: ANN001
    session, alert_settings, monkeypatch  # noqa: F811
) -> None:
    class Killed(BaseException):
        pass

    def killed(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        raise Killed

    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="fire")
    announce(session, "call.transcribed", seed_call(session, text="fire"))
    monkeypatch.setattr(alerts, "_send", killed)
    with pytest.raises(Killed):
        run_due(session, alert_settings)
    session.rollback()
    monkeypatch.undo()
    assert run_due(session, alert_settings)["sent"] == 1
    assert route.call_count == 1


@respx.mock
def test_the_same_event_raised_twice_alerts_once(session, alert_settings) -> None:  # noqa: ANN001, F811
    """A forced re-transcribe of a fresh call, say."""
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="fire", cooldown_seconds=0)
    call = seed_call(session, text="fire")
    announce(session, "call.transcribed", call)
    announce(session, "call.transcribed", call)
    run_due(session, alert_settings)
    assert route.call_count == 1


@respx.mock
def test_a_retry_is_dropped_once_the_twin_page_went_out(  # noqa: ANN001
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    route = respx.post(WEBHOOK)
    route.side_effect = [httpx.Response(500), httpx.Response(200)]
    page_rule(session)
    started = datetime.now(UTC)
    first = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings, started=started)
    announce(session, "call.paged", first)
    run_due(session, page_settings, now=started)
    twin = paged(session, channels[1], two_tone(0.5, 620, 850), page_settings, started=started)
    announce(session, "call.paged", twin)
    soon = datetime.now(UTC)
    assert run_due(session, page_settings, now=soon)["sent"] == 1
    run_due(session, page_settings, now=soon + timedelta(minutes=1))
    assert route.call_count == 2  # the failure and the twin; not a third
    assert [(r.call_id, r.ok, r.severity) for r in rows(session)] == [
        (first.id, False, "skipped"),
        (twin.id, True, "info"),
    ]


# --------------------------------------------------------------------------------------
# duplicates, backlog, old calls
# --------------------------------------------------------------------------------------


@respx.mock
def test_duplicates_backlog_and_old_calls_fire_nothing(session, alert_settings) -> None:  # noqa: ANN001, F811
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="fire", cooldown_seconds=0)
    rule(session, kind="talkgroup", pattern="1101", cooldown_seconds=0)
    primary = seed_call(session)
    copy, backlog, bulk, old = (seed_call(session, text="fire") for _ in range(4))
    copy.duplicate_of = primary.id
    backlog.ingest_priority, bulk.ingest_priority = "backlog", "bulk"
    old.started_at -= timedelta(minutes=31)
    session.commit()
    for call in (copy, backlog, bulk, old):
        for event in ("call.new", "call.transcribed"):
            assert evaluate(session, call.id, event=event, settings=alert_settings) == []
    assert not route.called


@respx.mock
def test_the_primary_is_not_alerted_on_again_after_its_copy_was(session, alert_settings) -> None:  # noqa: ANN001, F811
    """The seat moved after the alert: the winner is transcribed, and says the same words."""
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="fire", cooldown_seconds=0)
    loser, winner = seed_call(session, text="fire"), seed_call(session, text="fire")
    announce(session, "call.transcribed", loser)
    run_due(session, alert_settings)
    loser.duplicate_of = winner.id
    session.commit()
    announce(session, "call.transcribed", winner)
    run_due(session, alert_settings)
    assert route.call_count == 1


@respx.mock
def test_a_page_whose_call_became_a_copy_before_it_was_sent_links_to_the_primary(  # noqa: ANN001
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    """The primary's own pass takes this copy's pages as announced, so dropping it loses them."""
    import json

    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    page_rule(session)
    call = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings)
    announce(session, "call.paged", call)
    winner = paged(session, channels[0], [], page_settings)
    call.duplicate_of = winner.id
    session.commit()
    assert run_due(session, page_settings)["sent"] == 1
    body = json.loads(route.calls[0].request.content)
    assert body["call_id"] == winner.id
    assert body["url"].endswith(f"/calls/{winner.id}")


@respx.mock
def test_an_announced_page_is_judged_by_when_it_was_announced(  # noqa: ANN001
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    """A page the restart delayed is announced late on purpose, and must not be dropped here;
    one that sat in the queue through a long outage is."""
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    page_rule(session)
    late = datetime.now(UTC) - timedelta(minutes=50)
    call = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings, started=late)
    announce(session, "call.paged", call)
    assert run_due(session, page_settings)["sent"] == 1
    other = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings)
    announce(session, "call.paged", other)
    session.execute(update(AlertEvent).values(created_at=datetime.now(UTC) - timedelta(hours=3)))
    session.commit()
    assert run_due(session, page_settings) == {"events": 0, "sent": 0, "failed": 0}
    assert queued(session) == 0
    assert route.call_count == 1


@respx.mock
def test_a_twin_cut_off_mid_send_counts_as_delivered(  # noqa: ANN001
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    """It may have arrived, so the other channel's copy must not send the page again."""
    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    pages = page_rule(session)
    started = datetime.now(UTC)
    first = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings, started=started)
    cut = Notification(rule_id=pages.id, call_id=first.id, channel="webhook", severity="info", ok=False)
    cut.error = INTERRUPTED
    session.add(cut)
    session.commit()
    twin = paged(session, channels[1], two_tone(0.5, 620, 850), page_settings, started=started)
    announce(session, "call.paged", twin)
    assert run_due(session, page_settings) == {"events": 1, "sent": 0, "failed": 0}
    assert not route.called


# --------------------------------------------------------------------------------------
# a fresh page waits for nobody
# --------------------------------------------------------------------------------------

DEAD = "https://dead.example.test/hook"


@respx.mock
def test_a_fresh_page_goes_ahead_of_retries_and_other_alerts(  # noqa: ANN001
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    order: list[str] = []
    dead = respx.post(DEAD)
    dead.side_effect = lambda request: order.append("dead") or httpx.Response(503)
    respx.post(WEBHOOK).mock(side_effect=lambda request: order.append("page") or httpx.Response(200))
    rule(
        session, kind="keyword", pattern="fire", cooldown_seconds=0,
        channel_config={"webhook": {"url": DEAD}},
    )  # fmt: skip
    page_rule(session)
    now = datetime.now(UTC)
    for _ in range(3):
        announce(session, "call.transcribed", seed_call(session, text="fire"))
    run_due(session, page_settings, now=now + timedelta(seconds=1))
    assert order == ["dead"] * 3
    order.clear()
    # three retries are due, three more keyword alerts and a page have just been raised
    for _ in range(3):
        announce(session, "call.transcribed", seed_call(session, text="fire"))
    announce(session, "call.paged", paged(session, channels[0], two_tone(0.5, 620, 850), page_settings))
    run_due(session, page_settings, now=now + timedelta(seconds=30))
    assert order == ["page"] + ["dead"] * 6


@respx.mock
def test_a_dead_channel_costs_a_burst_of_pages_one_timeout(  # noqa: ANN001
    session, plan, channels, page_settings  # noqa: F811
) -> None:
    """Once a rule's channel has failed in a pass, its other deliveries wait for the rest."""
    order: list[str] = []
    respx.post(DEAD).mock(side_effect=lambda request: order.append("dead") or httpx.Response(503))
    respx.post(WEBHOOK).mock(side_effect=lambda request: order.append("page") or httpx.Response(200))
    page_rule(session).channel_config = {"webhook": {"url": DEAD}}
    page_rule(session)
    started = datetime.now(UTC)
    for n in range(3):
        call = paged(
            session, channels[0], two_tone(0.5, 620, 850), page_settings,
            started=started - timedelta(minutes=n),
        )  # fmt: skip
        announce(session, "call.paged", call)
    run_due(session, page_settings)
    assert sorted(order[:4]) == ["dead", "page", "page", "page"]
    assert order[4:] == ["dead", "dead"]


@respx.mock
def test_stale_events_cost_nothing_and_a_page_is_evaluated_first(  # noqa: ANN001
    session, plan, channels, page_settings, monkeypatch  # noqa: F811
) -> None:
    """After a long outage: the old events are not loaded, and the page jumps the rest."""
    respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="fire", cooldown_seconds=0)
    page_rule(session)
    for _ in range(3):
        announce(session, "call.transcribed", seed_call(session, text="fire"))
    session.execute(update(AlertEvent).values(created_at=datetime.now(UTC) - timedelta(hours=3)))
    late = seed_call(session, text="fire")  # an old call whose transcript has only just landed
    late.started_at -= timedelta(hours=1)
    session.commit()
    announce(session, "call.transcribed", late)
    fresh = seed_call(session, text="fire")
    announce(session, "call.transcribed", fresh)
    page = paged(session, channels[0], two_tone(0.5, 620, 850), page_settings)
    announce(session, "call.paged", page)

    loaded: list[int] = []
    summarize = alerts.summarize

    def spy(session_, call_id, *args):  # noqa: ANN001, ANN002, ANN202
        loaded.append(call_id)
        return summarize(session_, call_id, *args)

    monkeypatch.setattr(alerts, "summarize", spy)
    assert run_due(session, page_settings) == {"events": 3, "sent": 2, "failed": 0}
    assert loaded[0] == page.id
    assert set(loaded) == {page.id, fresh.id}


def test_an_event_whose_evaluation_raises_is_tried_again_and_then_dropped(  # noqa: ANN001
    session, alert_settings, monkeypatch  # noqa: F811
) -> None:
    rule(session, kind="keyword", pattern="fire")
    announce(session, "call.transcribed", seed_call(session, text="fire"))

    def broken(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("boom")

    monkeypatch.setattr(alerts, "summarize", broken)
    now = datetime.now(UTC)
    for _ in range(alerts.EVENT_ATTEMPTS):
        assert queued(session) == 1
        assert run_due(session, alert_settings, now=now)["events"] == 1
        now += alerts.EVENT_RETRY
    assert queued(session) == 0


@respx.mock
def test_the_worker_loop_sends_without_a_listener(session, alert_settings, monkeypatch) -> None:  # noqa: ANN001, F811
    """The evaluator thread on its own, as after a restart: the queue is read, not the bus."""
    import threading
    import time

    from app.worker import Worker

    route = respx.post(WEBHOOK).mock(return_value=httpx.Response(200))
    rule(session, kind="keyword", pattern="fire")
    announce(session, "call.transcribed", seed_call(session, text="fire"))
    worker = Worker(alert_settings)
    thread = threading.Thread(target=worker._evaluate_queue, daemon=True)  # noqa: SLF001
    thread.start()
    deadline = time.monotonic() + 10
    while not route.called and time.monotonic() < deadline:
        time.sleep(0.02)
    worker.stop.set()
    thread.join(timeout=5)
    assert route.call_count == 1 and not thread.is_alive()
