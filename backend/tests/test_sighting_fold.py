"""P5 derivation: ``radio_sightings`` folded from calls and radio events (alias-T7).

* rolling rows: one per radio, source and site, widened and counted, newest talkgroup;
* the worker pass: starts at an origin, folds what was inserted since, idempotent, waits
  for rows to settle, moves its watermark with the rows;
* the backfill: history at or below the origin, windowed, recorded, a rerun folds nothing,
  disjoint from the worker so nothing is counted twice; the CLI's windows;
* retention: heard rows age out, import rows never do;
* site merge and site delete with sightings in place.

Radio ids and aliases are synthetic.
"""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from typer.testing import CliRunner

from app.models import Call, Radio, RadioEvent, RadioSighting, Setting, Site, System, Talkgroup
from app.services import sighting_fold
from app.services.sightings import upsert_sighting
from tests.conftest import requires_db

pytestmark = requires_db

T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
LATER = datetime(2030, 1, 1, tzinfo=UTC)  # a ``now`` every test row has settled before
_SERIAL = itertools.count()


@pytest.fixture
def world(session) -> dict[str, Any]:  # noqa: ANN001
    system = System(name="Fold System", system_id=0x3A1, wacn=0xBEE00)
    session.add(system)
    session.flush()
    north, south = Site(system_id=system.id, name="North"), Site(system_id=system.id, name="South")
    session.add_all([north, south])
    session.flush()
    tg = {n: Talkgroup(system_id=system.id, tgid=n, alias=f"TG {n}") for n in (1101, 1202)}
    session.add_all(tg.values())
    radios = [Radio(system_id=system.id, radio_id=9_300_000 + n) for n in range(3)]
    session.add_all(radios)
    session.commit()
    return {
        "system": system,
        "north": north.id,
        "south": south.id,
        "tg": tg,
        "radios": [r.id for r in radios],
    }


def add_call(
    session, world, *, radio: int | None, site: int | None, at: datetime, tgid: int | None = 1101
) -> int:  # noqa: ANN001
    talkgroup = world["tg"][tgid] if tgid is not None else None
    call = Call(
        system_id=world["system"].id,
        site_id=site,
        radio_id=radio,
        talkgroup_id=talkgroup.id if talkgroup else None,
        talkgroup_ids=[tgid] if tgid is not None else [],
        recorded_at=at,
        started_at=at,
        started_local=at.replace(tzinfo=None),
        ended_at=at + timedelta(seconds=3),
        duration_s=Decimal("3.000"),
        file_path=f"fold/{next(_SERIAL)}_{at:%Y%m%d%H%M%S}.mp3",
        file_name=f"{at:%Y%m%d%H%M%S%f}.mp3",
        file_size=100,
    )
    session.add(call)
    session.commit()
    return call.id


def add_event(session, world, *, radio: int, site: int, at: datetime, tgid: int | None = None) -> int:  # noqa: ANN001
    event = RadioEvent(
        at=at,
        system_id=world["system"].id,
        site_id=site,
        kind="group_affiliation" if tgid else "unit_registration",
        radio_pk=radio,
        radio_id=9_300_000,
        talkgroup_tgid=tgid,
    )
    session.add(event)
    session.commit()
    return event.id


def rows(session) -> dict[tuple, tuple]:  # noqa: ANN001
    session.expire_all()
    return {
        (r.radio_pk, r.source, r.site_id): (r.count, r.first_at, r.last_at, r.tgid)
        for r in session.scalars(select(RadioSighting))
    }


def run(session, **kw: Any) -> sighting_fold.FoldReport:  # noqa: ANN001
    report = sighting_fold.run_pass(session, now=kw.pop("now", LATER), **kw)
    session.commit()
    return report


# ---- the worker pass ----------------------------------------------------------------


def test_the_first_pass_records_an_origin_and_folds_no_history(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    old = add_call(session, world, radio=a, site=world["north"], at=T0)
    report = run(session)
    assert report.sightings == 0 and rows(session) == {}
    state = sighting_fold.watermark(session)
    assert state["call"] == {"origin": old, "last": old}
    assert state["event"] == {"origin": 0, "last": 0}


def test_a_pass_folds_new_calls_into_one_rolling_row_per_radio_and_site(session, world) -> None:  # noqa: ANN001
    a, b, _ = world["radios"]
    north, south = world["north"], world["south"]
    run(session)  # origin on an empty archive
    add_call(session, world, radio=a, site=north, at=T0, tgid=1101)
    add_call(session, world, radio=a, site=north, at=T0 + timedelta(minutes=5), tgid=1202)
    add_call(session, world, radio=a, site=north, at=T0 + timedelta(minutes=9), tgid=None)  # a unit call
    add_call(session, world, radio=a, site=south, at=T0 + timedelta(minutes=1))
    add_call(session, world, radio=b, site=north, at=T0)
    add_call(session, world, radio=None, site=north, at=T0)  # no radio: says nothing
    add_call(session, world, radio=b, site=None, at=T0)  # no site: says nothing about where
    report = run(session)
    assert (report.calls, report.sightings) == (5, 3)
    assert rows(session) == {
        # newest talkgroup that was named: the unit call at +9 had none
        (a, "call", north): (3, T0, T0 + timedelta(minutes=9), 1202),
        (a, "call", south): (1, T0 + timedelta(minutes=1), T0 + timedelta(minutes=1), 1101),
        (b, "call", north): (1, T0, T0, 1101),
    }
    # The next pass adds to the same rows.
    add_call(session, world, radio=a, site=north, at=T0 - timedelta(days=1), tgid=1101)  # a late backlog file
    run(session)
    assert rows(session)[(a, "call", north)] == (4, T0 - timedelta(days=1), T0 + timedelta(minutes=9), 1202)


def test_a_rerun_folds_nothing_twice_and_the_watermark_moves_with_the_rows(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    run(session)
    newest = add_call(session, world, radio=a, site=world["north"], at=T0)
    add_event(session, world, radio=a, site=world["north"], at=T0, tgid=1101)
    run(session)
    before = rows(session)
    assert before[(a, "call", world["north"])][0] == 1
    assert before[(a, "event", world["north"])][0] == 1
    again = run(session)
    assert (again.calls, again.events, again.sightings) == (0, 0, 0)
    assert rows(session) == before
    assert sighting_fold.watermark(session)["call"]["last"] == newest

    # A pass that fails folds nothing and keeps its watermark.
    add_call(session, world, radio=a, site=world["north"], at=T0 + timedelta(hours=1))
    sighting_fold.run_pass(session, now=LATER)
    session.rollback()
    assert sighting_fold.watermark(session)["call"]["last"] == newest
    assert rows(session) == before
    run(session)
    assert rows(session)[(a, "call", world["north"])][0] == 2


def test_a_row_is_not_folded_until_it_has_settled(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    run(session)
    add_call(session, world, radio=a, site=world["north"], at=T0)
    fresh = run(session, now=datetime.now(UTC))  # ingested moments ago
    assert fresh.calls == 0 and rows(session) == {}
    assert run(session, now=datetime.now(UTC) + sighting_fold.SETTLE + timedelta(seconds=5)).calls == 1


def test_a_pass_is_capped_and_catches_up_over_the_next(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    run(session)
    for minute in range(5):
        add_call(session, world, radio=a, site=world["north"], at=T0 + timedelta(minutes=minute))
    assert run(session, max_rows=2).calls == 2
    assert run(session, max_rows=2).calls == 2
    assert run(session, max_rows=2).calls == 1
    assert rows(session)[(a, "call", world["north"])][0] == 5


def _burn_ids(session, table: str, n: int) -> None:  # noqa: ANN001
    """Skip ``n`` ids of ``table``'s sequence, as ON CONFLICT DO NOTHING inserts do."""
    session.execute(
        text(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"nextval(pg_get_serial_sequence('{table}', 'id')) + :n)"
        ),
        {"n": n},
    )
    session.commit()


@pytest.mark.parametrize("max_rows", [sighting_fold.PASS_ROWS, 2])
def test_an_id_gap_wider_than_a_pass_never_stalls_the_watermark(session, world, max_rows, caplog) -> None:  # noqa: ANN001
    """Ids are not dense: a run of burned sequence values wider than a pass's row budget
    must be stepped over, for calls and for radio events alike, not waited on forever."""
    a = world["radios"][0]
    north = world["north"]
    run(session)
    first_call = add_call(session, world, radio=a, site=north, at=T0)
    first_event = add_event(session, world, radio=a, site=north, at=T0, tgid=1101)
    gap = sighting_fold.PASS_ROWS + 50_000
    _burn_ids(session, "calls", gap)
    _burn_ids(session, "radio_events", gap)
    late_call = add_call(session, world, radio=a, site=north, at=T0 + timedelta(minutes=1))
    late_event = add_event(session, world, radio=a, site=north, at=T0 + timedelta(minutes=1), tgid=1202)
    assert late_call - first_call > gap and late_event - first_event > gap

    with caplog.at_level("INFO", logger="app.services.sighting_fold"):
        report = run(session, max_rows=max_rows)
    assert (report.calls, report.events) == (2, 2)
    state = sighting_fold.watermark(session)
    assert state["call"]["last"] == late_call
    assert state["event"]["last"] == late_event
    assert rows(session)[(a, "call", north)][0] == 2
    assert rows(session)[(a, "event", north)] == (2, T0, T0 + timedelta(minutes=1), 1202)

    # The gap after the last folded row is logged when the pass steps over it.
    caplog.clear()
    _burn_ids(session, "calls", gap)
    add_call(session, world, radio=a, site=north, at=T0 + timedelta(minutes=2))
    with caplog.at_level("INFO", logger="app.services.sighting_fold"):
        assert run(session, max_rows=max_rows).calls == 1
    assert any("unused" in r.getMessage() and "call" in r.getMessage() for r in caplog.records)
    # ...and a gap that has not been filled yet (nothing settled past it) moves nothing.
    _burn_ids(session, "calls", gap)
    before = sighting_fold.watermark(session)["call"]["last"]
    assert run(session, max_rows=max_rows).calls == 0
    assert sighting_fold.watermark(session)["call"]["last"] == before


def test_events_fold_beside_calls_as_their_own_source(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    north = world["north"]
    run(session)
    add_event(session, world, radio=a, site=north, at=T0, tgid=1202)
    add_event(
        session, world, radio=a, site=north, at=T0 + timedelta(minutes=1)
    )  # a registration: no talkgroup
    run(session)
    assert rows(session) == {(a, "event", north): (2, T0, T0 + timedelta(minutes=1), 1202)}


# ---- the backfill -------------------------------------------------------------------


def test_backfill_folds_history_once_and_never_what_the_worker_owns(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    north = world["north"]
    for day in range(10):
        add_call(session, world, radio=a, site=north, at=T0 + timedelta(days=day))
    add_event(session, world, radio=a, site=north, at=T0 + timedelta(days=2), tgid=1101)
    run(session)  # origin: everything above is history
    add_call(session, world, radio=a, site=north, at=T0 + timedelta(days=3))  # after the origin
    run(session)
    assert rows(session)[(a, "call", north)][0] == 1  # the worker's one

    report = sighting_fold.backfill(session, since=T0.date(), until=T0 + timedelta(days=10), step_days=4)
    assert (report.windows, report.calls, report.events) == (3, 10, 1)
    assert rows(session)[(a, "call", north)] == (11, T0, T0 + timedelta(days=9), 1101)
    assert rows(session)[(a, "event", north)][0] == 1

    # The same range again folds nothing; a wider one folds only what is new to it.
    again = sighting_fold.backfill(session, since=T0.date(), until=T0 + timedelta(days=10), step_days=4)
    assert (again.calls, again.events, again.skipped_windows) == (0, 0, 3)
    wider = sighting_fold.backfill(
        session, since=T0 - timedelta(days=2), until=T0 + timedelta(days=12), step_days=30
    )
    assert (wider.calls, wider.windows, wider.skipped_windows) == (0, 1, 0)
    assert rows(session)[(a, "call", north)][0] == 11


def test_a_dry_run_backfill_reads_and_writes_nothing(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    add_call(session, world, radio=a, site=world["north"], at=T0)
    report = sighting_fold.backfill(session, since=T0.date(), until=T0 + timedelta(days=1), dry_run=True)
    assert (report.calls, report.sightings, report.dry_run) == (1, 1, True)
    assert rows(session) == {}
    assert session.get(Setting, sighting_fold.WATERMARK_KEY) is None
    assert session.get(Setting, sighting_fold.BACKFILL_KEY) is None


def test_rebuild_starts_over_and_keeps_import_rows(session, world) -> None:  # noqa: ANN001
    a = world["radios"][0]
    north = world["north"]
    add_call(session, world, radio=a, site=north, at=T0)
    sighting_fold.backfill(session, since=T0.date(), until=T0 + timedelta(days=1))
    upsert_sighting(session, a, source="import", at=T0, site_text="Example Site 9", batch_id=4)
    session.commit()
    add_call(session, world, radio=a, site=north, at=T0 + timedelta(hours=1))
    sighting_fold.rebuild(session)
    assert set(rows(session)) == {(a, "import", None)}
    sighting_fold.backfill(session, since=T0.date(), until=T0 + timedelta(days=1))
    assert rows(session)[(a, "call", north)][0] == 2


def test_the_cli_walks_the_range_in_windows(session, world) -> None:  # noqa: ANN001
    from app.cli import app

    a = world["radios"][0]
    for day in (0, 3, 6, 9):
        add_call(session, world, radio=a, site=world["north"], at=T0 + timedelta(days=day))
    args = [
        "radios",
        "backfill-sightings",
        "--since",
        "2026-09-01",
        "--until",
        "2026-09-11",
        "--step-days",
        "3",
    ]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert '"windows": 4' in result.output and '"calls": 4' in result.output
    covered = sighting_fold._covered(session)["call"]  # noqa: SLF001 - the record is the point
    assert covered == [(datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 11, tzinfo=UTC))]
    rerun = CliRunner().invoke(app, args)
    assert rerun.exit_code == 0 and '"calls": 0' in rerun.output and '"skipped_windows": 4' in rerun.output
    assert rows(session)[(a, "call", world["north"])][0] == 4
    bad = CliRunner().invoke(app, [*args[:2], "--source", "rumour"])
    assert bad.exit_code == 2


# ---- retention ------------------------------------------------------------------------


def test_retention_ages_out_heard_rows_and_never_import_rows(session, world, tmp_path) -> None:  # noqa: ANN001
    from app.config import Settings
    from app.retention import apply_retention
    from tests.conftest import TEST_DATABASE_URL

    a, b, c = world["radios"]
    now = datetime.now(UTC)
    upsert_sighting(session, a, source="call", at=now - timedelta(days=400), site_id=world["north"])
    upsert_sighting(session, a, source="event", at=now - timedelta(days=366), site_id=world["north"])
    upsert_sighting(session, b, source="call", at=now - timedelta(days=10), site_id=world["north"])
    upsert_sighting(session, c, source="import", at=now - timedelta(days=4000), site_text="Old", batch_id=1)
    upsert_sighting(session, c, source="import", at=None, site_text="Undated", batch_id=1)
    session.commit()

    def left() -> list[tuple]:
        session.expire_all()
        found = session.execute(select(RadioSighting.radio_pk, RadioSighting.source, RadioSighting.site_text))
        return sorted(tuple(row) for row in found)

    def settings(keep: int) -> Settings:
        return Settings(
            _env_file=None,
            database_url=TEST_DATABASE_URL,
            audio_root=tmp_path,
            radio_sightings_keep_days=keep,
        )

    assert apply_retention(session, settings=settings(0), audio_root=tmp_path).radio_sightings_deleted == 0
    dry = apply_retention(session, settings=settings(365), audio_root=tmp_path, dry_run=True)
    assert dry.radio_sightings_deleted == 2 and len(left()) == 5
    report = apply_retention(session, settings=settings(365), audio_root=tmp_path)
    assert report.radio_sightings_deleted == 2
    assert report.as_dict()["radio_sightings_deleted"] == 2
    assert left() == [(b, "call", None), (c, "import", "Old"), (c, "import", "Undated")]


def test_the_keep_days_default_is_a_year() -> None:
    from app.config import Settings
    from app.runtime_settings import SETTINGS_SPEC

    assert Settings(_env_file=None).radio_sightings_keep_days == 365
    assert any(entry[0] == "radio_sightings_keep_days" for entry in SETTINGS_SPEC)


# ---- sites: merge and delete -------------------------------------------------------


def test_a_site_merge_folds_colliding_sightings_and_moves_the_rest(session, world) -> None:  # noqa: ANN001
    from app.services.sites import merge_sites

    a, b, _ = world["radios"]
    north, south = world["north"], world["south"]
    upsert_sighting(
        session, a, source="call", at=T0, site_id=north, tgid=1101, count=3, first_at=T0 - timedelta(days=1)
    )
    upsert_sighting(session, a, source="call", at=T0 + timedelta(hours=1), site_id=south, tgid=1202, count=2)
    upsert_sighting(session, a, source="event", at=T0, site_id=south)
    upsert_sighting(session, b, source="call", at=T0, site_id=south)
    upsert_sighting(session, b, source="import", at=None, site_id=south, site_text="South", batch_id=3)
    session.commit()

    result = merge_sites(session, session.get(Site, south), session.get(Site, north))
    assert result["moved"]["radio_sightings_folded"] == 1
    assert result["moved"]["radio_sightings"] == 3
    assert rows(session) == {
        (a, "call", north): (5, T0 - timedelta(days=1), T0 + timedelta(hours=1), 1202),
        (a, "event", north): (1, T0, T0, None),
        (b, "call", north): (1, T0, T0, None),
        (b, "import", north): (1, None, None, None),
    }


def test_deleting_a_site_clears_its_sightings_without_a_collision(session, world) -> None:  # noqa: ANN001
    from sqlalchemy import delete

    from app.services.sites import forget_site_sightings

    a = world["radios"][0]
    north, south = world["north"], world["south"]
    # Heard at both sites, and reported by a list at both under the same name: a bare
    # SET NULL would put two rows in one unique slot.
    upsert_sighting(session, a, source="call", at=T0, site_id=north)
    upsert_sighting(session, a, source="import", at=T0, site_id=north, site_text="Example", batch_id=1)
    upsert_sighting(session, a, source="import", at=T0, site_id=None, site_text="Example", batch_id=2)
    upsert_sighting(session, a, source="import", at=T0, site_id=north, site_text="Elsewhere", batch_id=1)
    session.commit()
    assert forget_site_sightings(session, north) == 2
    session.execute(delete(Site).where(Site.id == north))
    session.commit()
    left = {(r.source, r.site_id, r.site_text) for r in session.scalars(select(RadioSighting))}
    assert left == {("import", None, "Example"), ("import", None, "Elsewhere")}
    assert session.get(Site, south) is not None


def test_the_backfill_window_reads_the_started_at_index(session, world) -> None:  # noqa: ANN001
    """The window's query is a range on ``ix_calls_started_at`` when sequential scans are off.

    The planner prefers a sequential scan on a nearly empty table, so this turns that off to
    ask the only question that matters here: is there an index the window can walk.
    """
    from sqlalchemy.dialects import postgresql

    stmt = sighting_fold._call_groups(  # noqa: SLF001
        (Call.started_at >= T0, Call.started_at < T0 + timedelta(days=7), Call.id <= 10**9)
    )
    compiled = stmt.compile(dialect=postgresql.dialect())
    connection = session.connection()
    connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
    found = connection.exec_driver_sql(f"EXPLAIN {compiled}", compiled.params)
    plan = "\n".join(row[0] for row in found)
    session.rollback()
    # Any index range on started_at answers the question; which one the planner picks depends on
    # what other tests left in the shared database (e.g. a composite index that leads with it).
    index_lines = [line for line in plan.splitlines() if "Index" in line or "Index Cond" in line]
    assert any("started_at" in line for line in index_lines) or "ix_calls_started_at" in plan, plan


def test_the_worker_schedules_the_pass_every_quarter_hour(monkeypatch, settings) -> None:  # noqa: ANN001
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.worker import SIGHTINGS_INTERVAL_MINUTES, Worker

    monkeypatch.setattr(BackgroundScheduler, "start", lambda self, *a, **kw: None)  # register, never run
    worker = Worker(settings)
    worker.start_scheduler()
    job = worker.scheduler.get_job("radio_sightings")
    assert job is not None and job.func == worker.run_sightings
    assert job.trigger.interval == timedelta(minutes=SIGHTINGS_INTERVAL_MINUTES) == timedelta(minutes=15)


def test_the_worker_job_commits_a_pass_and_survives_a_failure(session, world, monkeypatch, settings) -> None:  # noqa: ANN001
    from app.worker import Worker

    a = world["radios"][0]
    Worker(settings).run_sightings()  # the origin
    add_call(session, world, radio=a, site=world["north"], at=T0)
    monkeypatch.setattr(sighting_fold, "SETTLE", timedelta(seconds=-60))
    Worker(settings).run_sightings()
    assert rows(session)[(a, "call", world["north"])][0] == 1

    def broken(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("boom")

    monkeypatch.setattr(sighting_fold, "run_pass", broken)
    Worker(settings).run_sightings()  # logged, not raised
