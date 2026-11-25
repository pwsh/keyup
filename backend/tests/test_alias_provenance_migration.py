"""``b1136f03b31c``: alias provenance columns, the candidates table, and the backfill.

On a database at the previous head with radios already in it, the upgrade must mark exactly
the radios that have an alias ``recorder`` / ``unknown`` (no time: it is not known), leave
every radio without one NULL, change nothing else on the row (``updated_at`` included), and
create the candidates table empty.  The batched backfill must cover a range wider than one
batch.  The downgrade drops the new table and columns and keeps every alias.  Aliases here
are synthetic (``UNIT_A1``).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from tests.conftest import BACKEND_DIR, requires_db
from tests.test_migration_roundtrip import scratch_url  # noqa: F401 - the fixture

pytestmark = requires_db

REVISION = "b1136f03b31c"
PREVIOUS = "3506d783396e"
NEW_COLUMNS = ("alias_source", "alias_confidence", "alias_updated_at", "alias_batch_id")


def _migration() -> Any:
    path = BACKEND_DIR / "alembic" / "versions" / f"{REVISION}_radio_alias_provenance.py"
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


def _columns(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = 'public' AND table_name = 'radios'"
                    )
                )
            }
    finally:
        engine.dispose()


def _radios(url: str, columns: str) -> dict[int, tuple]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                row[0]: tuple(row[1:])
                for row in conn.execute(text(f"SELECT radio_id, {columns} FROM radios"))
            }
    finally:
        engine.dispose()


def _seed(url: str) -> None:
    """Twelve radios at the previous head: ids spread out so the batches split them."""
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            system = conn.execute(
                text("INSERT INTO systems (name) VALUES ('Test System') RETURNING id")
            ).scalar()
            for n in range(12):
                conn.execute(
                    text(
                        "INSERT INTO radios (id, system_id, radio_id, alias, updated_at) "
                        "VALUES (:id, :system, :radio, :alias, '2026-01-01T00:00:00Z')"
                    ),
                    {
                        "id": 1 + n * 3,
                        "system": system,
                        "radio": 9_200_000 + n,
                        "alias": f"UNIT_A{n}" if n % 3 else None,
                    },
                )
    finally:
        engine.dispose()


def test_upgrade_backfills_legacy_aliases_and_downgrade_keeps_them(
    alembic_config: Any,
    scratch_url: str,  # noqa: F811
) -> None:
    from alembic import command

    command.upgrade(alembic_config, PREVIOUS)
    _seed(scratch_url)
    before = _radios(scratch_url, "alias, updated_at")

    command.upgrade(alembic_config, REVISION)
    assert set(NEW_COLUMNS) <= _columns(scratch_url)
    after = _radios(scratch_url, "alias, updated_at, alias_source, alias_confidence, alias_updated_at")
    assert {radio: row[:2] for radio, row in after.items()} == before  # alias, updated_at untouched
    for radio, (alias, _, source, confidence, changed_at) in after.items():
        if alias is None:
            assert (source, confidence) == (None, None), radio
        else:
            assert (source, confidence) == ("recorder", "unknown"), radio
        assert changed_at is None, radio
    engine = create_engine(scratch_url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM radio_alias_candidates")).scalar() == 0
            # The backfill in batches smaller than the id range, on rows it has not yet marked;
            # one already marked otherwise keeps its value.
            conn.execute(text("UPDATE radios SET alias_source = NULL, alias_confidence = NULL"))
            conn.execute(
                text(
                    "UPDATE radios SET alias_source = 'manual', alias_confidence = 'full' WHERE radio_id = 9200001"
                )
            )
            changed = _migration().backfill(conn, batch=4)
            conn.commit()
            assert changed == sum(1 for alias, *_ in before.values() if alias) - 1
            assert _migration().backfill(conn, batch=4) == 0  # idempotent
            conn.commit()
    finally:
        engine.dispose()
    rerun = _radios(scratch_url, "alias_source, alias_confidence")
    assert rerun[9_200_001] == ("manual", "full")
    assert (
        sum(1 for row in rerun.values() if row == ("recorder", "unknown"))
        == len([a for a, _ in before.values() if a]) - 1
    )

    command.downgrade(alembic_config, PREVIOUS)
    assert not set(NEW_COLUMNS) & _columns(scratch_url)
    assert _radios(scratch_url, "alias, updated_at") == before


def test_upgrade_on_an_empty_radios_table(alembic_config: Any, scratch_url: str) -> None:  # noqa: F811
    from alembic import command

    command.upgrade(alembic_config, REVISION)
    assert _radios(scratch_url, "alias_source") == {}
    command.downgrade(alembic_config, PREVIOUS)
    command.upgrade(alembic_config, REVISION)
    assert set(NEW_COLUMNS) <= _columns(scratch_url)
