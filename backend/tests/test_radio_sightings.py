"""P5 schema: ``radio_sightings``, ``radios.last_site_id`` / ``last_tgid`` (``6f79e26a5e16``).

* the migration on a database with radios in it: two NULL columns, a validated foreign key,
  an empty table with its rolling unique index; nothing else on a radio changes; the
  downgrade drops it all and keeps the radios;
* ingest moves the two columns from what the archive *heard* (a file, a push), newest wins,
  in the upsert it already issues;
* an import-sourced sighting can never move them (:mod:`app.services.sightings`).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, text

from app.ingest.service import ingest_file, upsert_radio
from app.models import SIGHTING_SOURCES, Call, Radio, RadioSighting, Site, System
from app.services import sightings
from tests.conftest import BACKEND_DIR, requires_db
from tests.test_call_upload import (  # noqa: F401 - the fixtures
    client,
    post,
    tagged_mp3,
    token,
    upload_settings,
)
from tests.test_migration_roundtrip import scratch_url  # noqa: F401 - the fixture
from tests.test_parser import PLAIN

REVISION = "6f79e26a5e16"
PREVIOUS = "b1136f03b31c"
NEW_COLUMNS = ("last_site_id", "last_tgid")
T0 = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)


# ---- the helper the importer will use (no database) ----------------------------------


def test_the_sources_split_into_heard_and_external() -> None:
    assert set(SIGHTING_SOURCES) == sightings.HEARD_SOURCES | sightings.EXTERNAL_SOURCES
    assert not sightings.HEARD_SOURCES & sightings.EXTERNAL_SOURCES
    assert {"import"} == sightings.EXTERNAL_SOURCES
    assert sightings.is_heard("call") and sightings.is_heard("event")
    assert not sightings.is_heard("import")
    with pytest.raises(ValueError, match="unknown sighting source"):
        sightings.is_heard("rumour")


def test_an_import_never_yields_last_heard_values() -> None:
    assert sightings.last_heard_values("import", site_id=7, tgid=1101) == {}
    assert sightings.last_heard_values("call", site_id=7, tgid=1101) == {"last_site_id": 7, "last_tgid": 1101}
    assert sightings.last_heard_values("event", site_id=7, tgid=None) == {"last_site_id": 7}
    assert sightings.last_heard_values("event", site_id=None, tgid=None) == {}
    with pytest.raises(ValueError):
        sightings.last_heard_values("csv", site_id=7, tgid=1)


# ---- the migration ------------------------------------------------------------------


def _migration() -> Any:
    path = BACKEND_DIR / "alembic" / "versions" / f"{REVISION}_radio_sightings.py"
    spec = importlib.util.spec_from_file_location(f"migration_{REVISION}", Path(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def alembic_config(scratch_url: str) -> Iterator[Any]:  # noqa: F811 - the imported fixture
    from alembic.config import Config

    config = Config(str(BACKEND_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    yield config


def _query(url: str, sql: str) -> list[tuple]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return [tuple(row) for row in conn.execute(text(sql))]
    finally:
        engine.dispose()


def _radio_columns(url: str) -> set[str]:
    return {
        row[0]
        for row in _query(
            url,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'radios'",
        )
    }


RADIO_SNAPSHOT = (
    "SELECT id, radio_id, alias, alias_source, last_seen_at, call_count, updated_at FROM radios ORDER BY id"
)


@requires_db
def test_upgrade_adds_null_columns_a_validated_key_and_an_empty_table(
    alembic_config: Any,
    scratch_url: str,  # noqa: F811
) -> None:
    from alembic import command

    assert _migration().down_revision == PREVIOUS
    command.upgrade(alembic_config, PREVIOUS)
    engine = create_engine(scratch_url)
    try:
        with engine.begin() as conn:
            system = conn.execute(
                text("INSERT INTO systems (name) VALUES ('Test System') RETURNING id")
            ).scalar()
            conn.execute(text("INSERT INTO sites (system_id, name) VALUES (:s, 'Central')"), {"s": system})
            for n in range(5):
                conn.execute(
                    text(
                        "INSERT INTO radios (system_id, radio_id, alias, last_seen_at, call_count, updated_at) "
                        "VALUES (:s, :r, :a, '2026-08-01T00:00:00Z', :n, '2026-01-01T00:00:00Z')"
                    ),
                    {"s": system, "r": 9_200_000 + n, "a": f"UNIT_A{n}" if n % 2 else None, "n": n},
                )
    finally:
        engine.dispose()
    before = _query(scratch_url, RADIO_SNAPSHOT)

    command.upgrade(alembic_config, REVISION)
    assert set(NEW_COLUMNS) <= _radio_columns(scratch_url)
    assert _query(scratch_url, RADIO_SNAPSHOT) == before  # nothing else on a radio moved
    assert _query(
        scratch_url, "SELECT count(*) FROM radios WHERE last_site_id IS NOT NULL OR last_tgid IS NOT NULL"
    ) == [(0,)]
    assert _query(scratch_url, "SELECT count(*) FROM radio_sightings") == [(0,)]
    # Added NOT VALID, then validated in its own transaction: it ends up valid.
    assert _query(
        scratch_url,
        "SELECT convalidated, confdeltype FROM pg_constraint WHERE conname = 'fk_radios_last_site_id_sites'",
    ) == [(True, "n")]  # n = ON DELETE SET NULL
    indexes = dict(
        _query(scratch_url, "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'radio_sightings'")
    )
    assert "UNIQUE" in indexes["uq_radio_sightings_rolling"]
    assert "COALESCE(site_id, 0)" in indexes["uq_radio_sightings_rolling"]
    assert "COALESCE(site_text, ''::text)" in indexes["uq_radio_sightings_rolling"]
    assert "last_at DESC" in indexes["ix_radio_sightings_radio_last"]
    assert "last_at DESC" in indexes["ix_radio_sightings_site_last"]
    assert "batch_id" in indexes["ix_radio_sightings_batch"]

    command.downgrade(alembic_config, PREVIOUS)
    assert not set(NEW_COLUMNS) & _radio_columns(scratch_url)
    assert _query(scratch_url, "SELECT to_regclass('radio_sightings')") == [(None,)]
    assert _query(scratch_url, RADIO_SNAPSHOT) == before
    command.upgrade(alembic_config, REVISION)  # and again after the way back
    assert set(NEW_COLUMNS) <= _radio_columns(scratch_url)


# ---- ingest: heard sightings move the radio ------------------------------------------


@pytest.fixture
def system_and_sites(session) -> tuple[int, int, int]:  # noqa: ANN001
    system = System(name="Sightings System")
    session.add(system)
    session.flush()
    north, south = Site(system_id=system.id, name="North"), Site(system_id=system.id, name="South")
    session.add_all([north, south])
    session.flush()
    return system.id, north.id, south.id


def _last(session, radio_pk: int) -> tuple:  # noqa: ANN001
    session.expire_all()
    radio = session.get(Radio, radio_pk)
    return radio.last_site_id, radio.last_tgid


@requires_db
def test_upsert_radio_keeps_the_newest_site_and_talkgroup(session, system_and_sites) -> None:  # noqa: ANN001
    system_id, north, south = system_and_sites

    def touch(at: datetime, **kw: Any) -> int:
        return upsert_radio(session, system_id, radio_id=9_200_100, wacn=0, home_system=0, seen_at=at, **kw)

    pk = touch(T0, site_id=north, tgid=1101)
    assert _last(session, pk) == (north, 1101)  # the insert
    touch(T0 + timedelta(minutes=5), site_id=south, tgid=1202)
    assert _last(session, pk) == (south, 1202)  # newer wins
    touch(T0 + timedelta(minutes=1), site_id=north, tgid=1101)
    assert _last(session, pk) == (south, 1202)  # a spooled older call does not walk it back
    touch(T0 + timedelta(minutes=9))
    assert _last(session, pk) == (south, 1202)  # a sighting with no site keeps the stored one
    touch(T0 + timedelta(minutes=10), site_id=north)
    assert _last(session, pk) == (north, 1202)  # each column on its own
    # A radio upserted with neither (the far end of a unit call) starts NULL.
    other = upsert_radio(session, system_id, radio_id=9_200_101, wacn=0, home_system=0, seen_at=T0)
    assert _last(session, other) == (None, None)


@requires_db
def test_a_file_ingest_sets_the_last_site_and_talkgroup(session, settings, fixture_audio) -> None:  # noqa: ANN001
    result = ingest_file(session, fixture_audio / PLAIN, settings=settings, audio_root=fixture_audio)
    call = session.get(Call, result.call_id)
    assert call.radio_id is not None and call.site_id is not None
    radio = session.get(Radio, call.radio_id)
    assert (radio.last_site_id, radio.last_tgid) == (call.site_id, call.talkgroup_ids[0])


@requires_db
def test_a_pushed_call_sets_the_last_site_and_talkgroup(client, session, token, tagged_mp3) -> None:  # noqa: ANN001, F811
    assert post(client, tagged_mp3, audioName="1701-1756494000.mp3").status_code == 200
    call = session.execute(select(Call)).scalar_one()
    radio = session.get(Radio, call.radio_id)
    assert radio.last_tgid == 1701
    assert radio.last_site_id == call.site_id


# ---- sightings: rolling rows, and an import never touches the radio -------------------


@requires_db
def test_a_sighting_is_one_rolling_row_per_radio_source_and_site(session, system_and_sites) -> None:  # noqa: ANN001
    system_id, north, _ = system_and_sites
    pk = upsert_radio(session, system_id, radio_id=9_200_200, wacn=0, home_system=0, seen_at=T0)
    first = sightings.upsert_sighting(session, pk, source="call", at=T0, site_id=north, tgid=1101)
    again = sightings.upsert_sighting(
        session, pk, source="call", at=T0 - timedelta(hours=1), site_id=north, tgid=1999
    )
    later = sightings.upsert_sighting(session, pk, source="call", at=T0 + timedelta(hours=1), site_id=north)
    assert first == again == later
    session.expire_all()
    row = session.get(RadioSighting, first)
    assert (row.first_at, row.last_at, row.count) == (T0 - timedelta(hours=1), T0 + timedelta(hours=1), 3)
    assert row.tgid == 1101  # the older sighting's talkgroup lost; the newest had none
    # Another source, or a site known only by name, is another row.
    by_event = sightings.upsert_sighting(session, pk, source="event", at=T0, site_id=north)
    named = sightings.upsert_sighting(
        session, pk, source="import", at=None, site_text="Example Site 5", batch_id=1
    )
    named_again = sightings.upsert_sighting(
        session, pk, source="import", at=None, site_text="Example Site 5", batch_id=2
    )
    assert len({first, by_event, named}) == 3 and named == named_again
    session.expire_all()
    imported = session.get(RadioSighting, named)
    assert (imported.first_at, imported.last_at, imported.count, imported.batch_id) == (None, None, 2, 2)


@requires_db
def test_an_import_sighting_never_touches_the_radio(session, system_and_sites) -> None:  # noqa: ANN001
    system_id, north, south = system_and_sites
    pk = upsert_radio(
        session, system_id, radio_id=9_200_300, wacn=0, home_system=0, seen_at=T0, site_id=north, tgid=1101
    )
    session.commit()
    columns = ("last_seen_at", "first_seen_at", "last_site_id", "last_tgid", "call_count", "updated_at")

    def snapshot() -> tuple:
        session.expire_all()
        radio = session.get(Radio, pk)
        return tuple(getattr(radio, name) for name in columns)

    before = snapshot()
    sightings.upsert_sighting(
        session,
        pk,
        source="import",
        at=T0 + timedelta(days=30),
        site_id=south,
        site_text="South",
        tgid=1999,
        nac=0x3A1,
        batch_id=77,
    )
    session.commit()
    assert snapshot() == before
    # The importer's half of the rule: nothing for the radio row, whatever the report says.
    assert sightings.last_heard_values("import", site_id=south, tgid=1999) == {}
    # And it must say which batch reported it; a heard sighting must not claim one.
    with pytest.raises(ValueError, match="batch_id"):
        sightings.upsert_sighting(session, pk, source="import", at=T0, site_text="South")
    with pytest.raises(ValueError, match="no import batch"):
        sightings.upsert_sighting(session, pk, source="call", at=T0, site_id=north, batch_id=77)
