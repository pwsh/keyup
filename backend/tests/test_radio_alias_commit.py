"""P3 radio alias import: commit, revert, idempotency, drift, CLI (``app.ingest.radio_alias_commit``).

* commit applies the reviewed plan through the alias rule (source ``import``), keeps every
  value as a candidate, writes external sightings and never a radio's last-heard columns;
* revert restores only what the radio still holds from the batch, and subtracts the batch's
  share of candidate and sighting rows that another batch also reported;
* the same list committed twice is refused unless forced; a plan that drifted since the
  dry run is refused outright;
* ``keyup radios import`` / ``--apply`` / ``import-revert`` end to end.

Every alias and id here is synthetic.
"""

from __future__ import annotations

import csv
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app.ingest import radio_alias_commit as rc
from app.ingest import radio_alias_import as imp
from app.models import (
    ActivityEvent,
    Radio,
    RadioAliasCandidate,
    RadioImportBatch,
    RadioImportChange,
    RadioSighting,
    Site,
    System,
    Talkgroup,
)
from app.services.alias import apply_alias
from tests.conftest import FIXTURES, requires_db

pytestmark = requires_db

UTC_ZONE = ZoneInfo("UTC")
SIGHTING = FIXTURES / "radio_alias_sighting.csv"
SYSTEM_MAP = {"ALPHA": "Alpha Net", "BETA": "skip"}
HEARD = datetime(2026, 9, 1, 12, tzinfo=UTC)


def _archive(session) -> dict[str, int]:  # noqa: ANN001
    alpha = System(name="Alpha Net")
    beta = System(name="Beta Net")
    session.add_all([alpha, beta])
    session.flush()
    north = Site(system_id=alpha.id, name="North")
    session.add_all([north, Talkgroup(system_id=alpha.id, tgid=1101, alias="TG A")])
    session.flush()
    heard = {"last_seen_at": HEARD, "last_site_id": north.id, "last_tgid": 1101, "call_count": 42}
    radios = {
        "a1": Radio(system_id=alpha.id, radio_id=1000001, alias="OLD_A1", alias_source="recorder", **heard),
        "a2": Radio(system_id=alpha.id, radio_id=1000002, alias="MANUAL_A2", alias_source="manual"),
        "a8x": Radio(system_id=alpha.id, radio_id=1000008, wacn=0xBEE01, home_system_id=0x30),
        "a8": Radio(system_id=alpha.id, radio_id=1000008, wacn=0xBEE01, home_system_id=0x1A),
        "b1": Radio(system_id=beta.id, radio_id=1000001, alias="BETA_ONE", alias_source="talker"),
    }
    session.add_all(radios.values())
    session.commit()
    return {"alpha": alpha.id, "north": north.id, **{k: r.id for k, r in radios.items()}}


def _dry_run(
    session,  # noqa: ANN001
    data: bytes,
    *,
    system_map: dict[str, str] = SYSTEM_MAP,
    options: dict | None = None,
) -> int:
    fmt, records = imp.read_records(data, tz=UTC_ZONE)
    result = imp.plan(session, records, source_format=fmt, system_map=system_map)
    batch = imp.create_dry_run_batch(
        session,
        result,
        sha256=hashlib.sha256(data).hexdigest(),
        filename="list.csv",
        origin="external monitor, test county",
        created_by="tests",
        options=options or {"format": "auto", "shared_alias_min": result.shared_alias_min},
    )
    session.commit()
    return batch.id


def _radio_state(session) -> dict[int, tuple]:  # noqa: ANN001
    return {
        r.id: (
            r.alias,
            r.alias_source,
            r.alias_confidence,
            r.alias_updated_at,
            r.alias_batch_id,
            r.last_seen_at,
            r.last_site_id,
            r.last_tgid,
            r.call_count,
        )
        for r in session.scalars(select(Radio))
    }


def _count(session, model) -> int:  # noqa: ANN001
    return session.scalar(select(func.count()).select_from(model))


def _commit(session, batch_id: int, **kw) -> rc.CommitResult:  # noqa: ANN001, ANN003
    result = rc.commit(session, batch_id, by="tests", **kw)
    session.commit()
    session.expire_all()
    return result


def _revert(session, batch_id: int) -> rc.RevertResult:  # noqa: ANN001
    result = rc.revert(session, batch_id, by="tests")
    session.commit()
    session.expire_all()
    return result


# ---- commit and revert ------------------------------------------------------------------


def test_commit_then_revert_round_trips(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    before = _radio_state(session)
    radios_before = _count(session, Radio)
    batch_id = _dry_run(session, SIGHTING.read_bytes())

    result = _commit(session, batch_id)
    assert result.radios_changed == 2  # a1 (over a recorder alias) and a8 (empty)
    a1 = session.get(Radio, ids["a1"])
    assert (a1.alias, a1.alias_source, a1.alias_confidence, a1.alias_batch_id) == (
        "UNIT_A1",
        "import",
        "head7",
        batch_id,
    )
    assert a1.alias_updated_at == datetime(2026, 10, 24, 19, 51, tzinfo=UTC)  # the list's date
    # never the radio's own last-heard columns, and never a new radio
    assert (a1.last_seen_at, a1.last_site_id, a1.last_tgid, a1.call_count) == (HEARD, ids["north"], 1101, 42)
    assert _count(session, Radio) == radios_before
    a2 = session.get(Radio, ids["a2"])
    assert (a2.alias, a2.alias_source) == ("MANUAL_A2", "manual")
    assert session.get(Radio, ids["a8"]).alias == "UNIT_A8"
    assert session.get(Radio, ids["a8x"]).alias is None
    assert before[ids["b1"]] == _radio_state(session)[ids["b1"]]  # BETA skipped

    # every value is a candidate, the manual-locked one included
    candidates = session.scalars(select(RadioAliasCandidate).where(RadioAliasCandidate.source == "import")).all()
    assert {(c.radio_pk, c.value, c.batch_id) for c in candidates} == {
        (ids["a1"], "UNIT_A1", batch_id),
        (ids["a2"], "UNIT_A2_LONG", batch_id),
        (ids["a8"], "UNIT_A8", batch_id),
    }
    sightings = {s.radio_pk: s for s in session.scalars(select(RadioSighting))}
    assert set(sightings) == {ids["a1"], ids["a2"], ids["a8"]}
    assert {s.source for s in sightings.values()} == {"import"}
    s1 = sightings[ids["a1"]]
    assert (s1.site_id, s1.site_text, s1.tgid, s1.wacn, s1.count, s1.batch_id) == (
        ids["north"],
        None,
        1101,
        0xBEE01,
        1,
        batch_id,
    )
    # the list's NETSYS, NAC and control channel are report-only corroboration
    assert (s1.system_p25, s1.nac, s1.control_frequency_hz) == (None, None, None)
    assert sightings[ids["a2"]].site_text == "SOUTH"  # a site keyup does not know stays text

    fields = {
        (c.radio_pk, c.field): (c.old_value, c.new_value)
        for c in session.scalars(select(RadioImportChange).where(RadioImportChange.batch_id == batch_id))
    }
    assert fields[(ids["a1"], "alias")] == ("OLD_A1", "UNIT_A1")
    assert fields[(ids["a1"], "alias_source")] == ("recorder", "import")
    assert fields[(ids["a1"], "alias_batch_id")] == (None, str(batch_id))
    assert (ids["a2"], "alias") not in fields  # nothing changed there
    batch = session.get(RadioImportBatch, batch_id)
    assert batch.status == "committed" and batch.committed_at is not None
    assert batch.report["commit"]["radios_changed"] == 2
    assert session.scalar(select(func.count()).where(ActivityEvent.kind == "radio.import_committed")) == 1

    reverted = _revert(session, batch_id)
    assert (reverted.aliases_restored, reverted.aliases_kept) == (2, 0)
    assert _radio_state(session) == before
    assert _count(session, RadioSighting) == 0
    assert session.scalar(select(func.count()).where(RadioAliasCandidate.source == "import")) == 0
    batch = session.get(RadioImportBatch, batch_id)
    assert batch.status == "reverted" and batch.reverted_at is not None
    assert _count(session, RadioImportChange) > 0  # kept as the audit record


def test_revert_keeps_a_later_manual_edit(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    batch_id = _dry_run(session, SIGHTING.read_bytes())
    _commit(session, batch_id)
    apply_alias(session, session.get(Radio, ids["a1"]), "MY_NAME", source="manual", by="tests")
    session.commit()

    result = _revert(session, batch_id)
    assert (result.aliases_restored, result.aliases_kept) == (1, 1)  # a8 restored, a1 kept
    a1 = session.get(Radio, ids["a1"])
    assert (a1.alias, a1.alias_source) == ("MY_NAME", "manual")
    assert session.get(Radio, ids["a8"]).alias is None
    # the batch's candidates go; the operator's stays
    assert {c.source for c in session.scalars(select(RadioAliasCandidate))} == {"manual"}


def _list(rows: list[tuple[str, str, str, int]]) -> bytes:
    lines = ["radio_id,alias,system,last_heard,site,tgid"]
    lines += [f"1000001,{alias},ALPHA,{when},{site},{tgid}" for alias, when, site, tgid in rows]
    return ("\n".join(lines) + "\n").encode()


def _shared_batches(session) -> tuple[dict[str, int], int, int]:  # noqa: ANN001
    ids = _archive(session)
    a = _dry_run(session, _list([("UNIT_A1", "2026-10-01", "NORTH", 1101), ("UNIT_A1", "2026-10-02", "NORTH", 1101)]))
    _commit(session, a)
    b = _dry_run(session, _list([("UNIT_A1_FULL", "2026-10-05", "NORTH", 1102)]))
    _commit(session, b)
    (row,) = session.scalars(select(RadioSighting)).all()
    assert (row.count, row.batch_id, row.tgid) == (3, b, 1102)
    assert (row.first_at.day, row.last_at.day) == (1, 5)
    assert session.get(Radio, ids["a1"]).alias == "UNIT_A1_FULL"  # extends the seven characters
    return ids, a, b


def test_a_shared_sighting_keeps_the_other_batch_when_the_older_is_reverted(session) -> None:  # noqa: ANN001
    ids, a, b = _shared_batches(session)
    result = _revert(session, a)
    assert (result.sightings_deleted, result.sightings_reduced) == (0, 1)
    (row,) = session.scalars(select(RadioSighting)).all()
    assert (row.count, row.batch_id, row.tgid) == (1, b, 1102)
    assert row.first_at == row.last_at == datetime(2026, 10, 5, tzinfo=UTC)
    assert {c.value for c in session.scalars(select(RadioAliasCandidate))} == {"UNIT_A1_FULL"}
    assert result.aliases_kept == 1  # b's value stands
    assert session.get(Radio, ids["a1"]).alias == "UNIT_A1_FULL"

    # b's own old value was a's — a reverted batch — so the radio goes back to before both
    _revert(session, b)
    a1 = session.get(Radio, ids["a1"])
    assert (a1.alias, a1.alias_source, a1.alias_batch_id) == ("OLD_A1", "recorder", None)
    assert _count(session, RadioSighting) == 0
    assert _count(session, RadioAliasCandidate) == 0


def test_a_shared_sighting_keeps_the_other_batch_when_the_newer_is_reverted(session) -> None:  # noqa: ANN001
    ids, a, b = _shared_batches(session)
    result = _revert(session, b)
    assert result.aliases_restored == 1
    a1 = session.get(Radio, ids["a1"])
    assert (a1.alias, a1.alias_batch_id) == ("UNIT_A1", a)  # a is still committed
    (row,) = session.scalars(select(RadioSighting)).all()
    assert (row.count, row.batch_id, row.tgid) == (2, a, 1101)
    assert (row.first_at.day, row.last_at.day) == (1, 2)
    (candidate,) = session.scalars(select(RadioAliasCandidate)).all()
    assert (candidate.value, candidate.sightings, candidate.batch_id) == ("UNIT_A1", 2, a)


def test_reverting_a_batch_hands_its_alias_to_a_live_batch_that_also_reported_it(session) -> None:  # noqa: ANN001
    """b reports the value a already wrote (``no_change``, the alias keeps naming a): taking a
    back must not remove what b still says; the alias stays, claimed by b, and taking b
    back afterwards restores what was there before either."""
    ids = _archive(session)
    a = _dry_run(session, _list([("UNIT_A1", "2026-10-01", "NORTH", 1101)]))
    _commit(session, a)
    b = _dry_run(session, _list([("UNIT_A1", "2026-10-05", "NORTH", 1101)]))
    assert _commit(session, b).alias_decisions["no_change"] == 1
    assert session.get(Radio, ids["a1"]).alias_batch_id == a

    result = _revert(session, a)
    assert (result.aliases_handed_over, result.aliases_restored, result.aliases_kept) == (1, 0, 0)
    a1 = session.get(Radio, ids["a1"])
    assert (a1.alias, a1.alias_source, a1.alias_batch_id) == ("UNIT_A1", "import", b)
    (candidate,) = session.scalars(select(RadioAliasCandidate)).all()
    assert (candidate.value, candidate.sightings, candidate.batch_id) == ("UNIT_A1", 1, b)

    result = _revert(session, b)
    assert result.aliases_restored == 1
    a1 = session.get(Radio, ids["a1"])
    assert (a1.alias, a1.alias_source, a1.alias_batch_id) == ("OLD_A1", "recorder", None)
    assert _count(session, RadioAliasCandidate) == 0


def test_reverting_with_no_other_batch_reporting_the_value_restores(session) -> None:  # noqa: ANN001
    """The hand-over needs the same value: a live batch that reported something else does
    not keep this batch's alias."""
    ids = _archive(session)
    a = _dry_run(session, _list([("UNIT_A1", "2026-10-01", "NORTH", 1101)]))
    _commit(session, a)
    b = _dry_run(session, _list([("OTHER_NAME", "2026-09-01", "NORTH", 1101)]))
    _commit(session, b)
    assert session.get(Radio, ids["a1"]).alias == "UNIT_A1"
    result = _revert(session, a)
    assert (result.aliases_handed_over, result.aliases_restored) == (0, 1)
    assert session.get(Radio, ids["a1"]).alias == "OLD_A1"


def test_revert_subtracts_only_its_share_of_a_row_with_outside_evidence(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    batch_id = _dry_run(session, SIGHTING.read_bytes())
    _commit(session, batch_id)
    # evidence on the same rows that no batch recorded (a later writer's own count)
    row = session.scalar(select(RadioSighting).where(RadioSighting.radio_pk == ids["a1"]))
    row.count += 4
    session.commit()
    _revert(session, batch_id)
    row = session.scalar(select(RadioSighting).where(RadioSighting.radio_pk == ids["a1"]))
    assert (row.count, row.batch_id) == (4, None)


# ---- idempotency and drift --------------------------------------------------------------


def test_the_same_list_is_not_committed_twice_unless_forced(session) -> None:  # noqa: ANN001
    _archive(session)
    data = SIGHTING.read_bytes()
    first = _dry_run(session, data)
    _commit(session, first)
    with pytest.raises(rc.ImportStateError, match="committed"):
        rc.commit(session, first)
    session.rollback()

    again = _dry_run(session, data)
    with pytest.raises(rc.DuplicateImport) as caught:
        rc.commit(session, again)
    assert caught.value.duplicate_of == first
    session.rollback()
    assert session.get(RadioImportBatch, again).status == "dry_run"

    forced = _commit(session, again, force=True)
    assert forced.forced and forced.radios_changed == 0  # identical values are no_change
    assert forced.alias_decisions["no_change"] == 2
    a1_candidate = session.scalar(select(RadioAliasCandidate).where(RadioAliasCandidate.value == "UNIT_A1"))
    assert a1_candidate.sightings == 2

    # a different map (or other options) is a different import
    other = _dry_run(session, data, system_map={"ALPHA": "Alpha Net", "BETA": "skip", "GAMMA": "skip"})
    assert rc.find_duplicate(session, session.get(RadioImportBatch, other)) is None
    # once the first is reverted only the forced copy still counts
    _revert(session, first)
    third = _dry_run(session, data)
    assert rc.find_duplicate(session, session.get(RadioImportBatch, third)) == again


def test_two_commits_of_the_same_list_at_once_let_only_one_through(session) -> None:  # noqa: ANN001
    """The duplicate check and the start of a commit hold an advisory lock on the list:
    a second commit of the same file, map and options started at the same moment waits,
    then sees the first and is refused."""
    import threading

    from sqlalchemy import text

    from app.db import SessionLocal

    _archive(session)
    data = SIGHTING.read_bytes()
    first, second = _dry_run(session, data), _dry_run(session, data)

    # Deterministic part: while another transaction holds the list's lock, a commit of it
    # cannot get past the duplicate check.
    holder = SessionLocal()
    try:
        holder.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(
                "radio_import:" + rc.duplicate_key(session.get(RadioImportBatch, first)), 0
            )))
        )
        session.execute(text("SET lock_timeout = '300ms'"))
        with pytest.raises(Exception, match="lock"):
            rc.commit(session, first, by="tests", chunk=None)
        session.rollback()
        session.execute(text("RESET lock_timeout"))
        session.commit()
    finally:
        holder.rollback()
        holder.close()

    # The race itself: both start together; exactly one commits.
    barrier = threading.Barrier(2)
    outcomes: dict[int, str] = {}

    def go(batch_id: int) -> None:
        db = SessionLocal()
        try:
            barrier.wait()
            rc.commit(db, batch_id, by="tests")
            outcomes[batch_id] = "committed"
        except rc.DuplicateImport:
            db.rollback()
            outcomes[batch_id] = "duplicate"
        finally:
            db.close()

    threads = [threading.Thread(target=go, args=(b,)) for b in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(outcomes.values()) == ["committed", "duplicate"]
    session.expire_all()
    statuses = sorted(session.get(RadioImportBatch, b).status for b in (first, second))
    assert statuses == ["committed", "dry_run"]


def test_only_a_committed_batch_reverts(session) -> None:  # noqa: ANN001
    _archive(session)
    batch_id = _dry_run(session, SIGHTING.read_bytes())
    with pytest.raises(rc.ImportStateError, match="dry_run"):
        rc.revert(session, batch_id)
    session.rollback()
    with pytest.raises(LookupError):
        rc.commit(session, 999)
    session.rollback()


def test_a_drifted_plan_is_refused_and_writes_nothing(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    batch_id = _dry_run(session, SIGHTING.read_bytes())
    # an operator names a1 between the dry run and the commit: the import would now be kept
    apply_alias(session, session.get(Radio, ids["a1"]), "OPERATOR", source="manual")
    session.commit()
    counts = {m: _count(session, m) for m in (RadioAliasCandidate, RadioSighting, RadioImportChange)}

    with pytest.raises(rc.PlanDrift) as caught:
        rc.commit(session, batch_id)
    session.rollback()
    drift = caught.value.detail
    assert drift["rows_changed"] == 1
    assert drift["reviewed"] == [{"line_no": 2, "status": "matched", "radio_pk": ids["a1"], "outcome": "applied"}]
    assert drift["now"][0]["outcome"] == "kept_manual"
    assert drift["reviewed_summary"]["alias"]["applied"] == 2
    assert {m: _count(session, m) for m in counts} == counts
    assert session.get(RadioImportBatch, batch_id).status == "dry_run"
    with pytest.raises(rc.PlanDrift):  # force covers duplicates, never drift
        rc.commit(session, batch_id, force=True)
    session.rollback()


def test_an_immaterial_change_still_commits(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    batch_id = _dry_run(session, SIGHTING.read_bytes())
    # a different recorder alias: the import still replaces it, as the report said
    session.get(Radio, ids["a1"]).alias = "OTHER_A1"
    session.commit()
    _commit(session, batch_id)
    changes = {
        c.field: c.old_value
        for c in session.scalars(select(RadioImportChange).where(RadioImportChange.radio_pk == ids["a1"]))
    }
    assert changes["alias"] == "OTHER_A1"  # the value actually replaced


def test_a_batch_without_stored_records_cannot_commit(session) -> None:  # noqa: ANN001
    _archive(session)
    batch_id = _dry_run(session, SIGHTING.read_bytes())
    batch = session.get(RadioImportBatch, batch_id)
    batch.report = {k: v for k, v in batch.report.items() if k != "records"}
    session.commit()
    with pytest.raises(rc.ImportStateError, match="no stored records"):
        rc.commit(session, batch_id)
    session.rollback()


def test_records_survive_the_batch_row() -> None:
    _, records = imp.read_records(SIGHTING.read_bytes(), tz=UTC_ZONE)
    assert imp.load_records(imp.dump_records(records)) == records


# ---- CLI --------------------------------------------------------------------------------


def _cli(*args: str):  # noqa: ANN202
    from typer.testing import CliRunner

    from app.cli import app

    return CliRunner().invoke(app, list(args))


def test_the_cli_dry_runs_applies_and_reverts(session, tmp_path: Path) -> None:  # noqa: ANN001
    ids = _archive(session)
    listing = tmp_path / "list.csv"
    listing.write_bytes(SIGHTING.read_bytes())
    out = tmp_path / "report.csv"

    dry = _cli(
        "radios", "import", str(listing),
        "--system-map", "ALPHA=Alpha Net", "--system-map", "BETA=skip",
        "--origin", "external monitor, test county", "--report", str(out),
    )  # fmt: skip
    assert dry.exit_code == 0, dry.output
    session.expire_all()
    (batch,) = session.scalars(select(RadioImportBatch)).all()
    assert f"batch {batch.id} (dry_run)" in dry.output
    assert "not heard by this archive" in dry.output and "origin:   external monitor" in dry.output
    assert f"keyup radios import --apply {batch.id}" in dry.output
    assert batch.origin == "external monitor, test county" and batch.created_by == "cli"
    assert session.get(Radio, ids["a1"]).alias == "OLD_A1"  # a dry run writes nothing
    header = next(csv.reader(out.open()))
    assert tuple(header) == imp.ROW_COLUMNS

    applied = _cli("radios", "import", "--apply", str(batch.id))
    assert applied.exit_code == 0, applied.output
    assert f"batch {batch.id} committed" in applied.output
    session.expire_all()
    assert session.get(Radio, ids["a1"]).alias == "UNIT_A1"

    twice = _cli("radios", "import", "--apply", str(batch.id))
    assert twice.exit_code == 1 and "only a dry run" in twice.output

    repeat = _cli("radios", "import", str(listing), "--system-map", "ALPHA=Alpha Net", "--system-map", "BETA=skip")
    assert repeat.exit_code == 0 and f"already committed as batch {batch.id}" in repeat.output
    second = max(session.scalars(select(RadioImportBatch.id)).all())
    dup = _cli("radios", "import", "--apply", str(second))
    assert dup.exit_code == 1 and "already committed" in dup.output

    reverted = _cli("radios", "import-revert", str(batch.id))
    assert reverted.exit_code == 0, reverted.output
    session.expire_all()
    assert session.get(Radio, ids["a1"]).alias == "OLD_A1"
    assert session.get(RadioImportBatch, batch.id).status == "reverted"
    assert _cli("radios", "import-revert", str(batch.id)).exit_code == 1


def test_the_cli_refuses_bad_arguments(session, tmp_path: Path) -> None:  # noqa: ANN001
    _archive(session)
    listing = tmp_path / "list.csv"
    listing.write_bytes(SIGHTING.read_bytes())
    assert _cli("radios", "import", str(listing)).exit_code == 2  # no system map
    assert _cli("radios", "import", str(listing), "--system-map", "ALPHA").exit_code == 2
    assert _cli("radios", "import", "--apply", "1", str(listing)).exit_code == 2
    # there is no way to create radios from a list
    assert _cli("radios", "import", str(listing), "--system-map", "ALPHA=Alpha Net", "--create-missing").exit_code == 2
    assert _cli("radios", "import", "--apply", "999").exit_code == 1
    assert _count(session, RadioImportBatch) == 0


# ---- chunked commit / revert (T6b) ------------------------------------------------------
#
# A list of thousands of radios used to apply in one transaction holding every radio's row
# lock (~30 s for 5,000); ingest of a call from any of them waited.  Commit and revert now
# take ``chunk`` radios per transaction and keep a cursor in ``report.progress``.


def _reset(session) -> None:  # noqa: ANN001
    """What the ``session`` fixture does, again, inside one test."""
    from sqlalchemy import text

    from app import runtime_settings
    from app.models import Base

    session.rollback()
    session.expire_all()
    names = ", ".join(f'"{t}"' for t in Base.metadata.tables)
    session.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    session.commit()
    runtime_settings.invalidate()


def _bulk_archive(session, n: int) -> dict[str, int]:  # noqa: ANN001
    """``n`` radios on Alpha Net, inserted in *descending* ``radio_id`` so the row order a
    chunk follows (``radios.id``) is the reverse of the lock order (``radio_id``).  Every
    7th radio has an operator's alias (kept), every 3rd a recorder alias (replaced), the
    rest none.  The last two numbers also have a second form the list never names (the
    plain form is the one a list row without NETSYS matches)."""
    from sqlalchemy import insert

    alpha = System(name="Alpha Net")
    session.add(alpha)
    session.flush()
    north = Site(system_id=alpha.id, name="North")
    session.add(north)
    session.flush()
    rows = []
    for i in reversed(range(n)):
        alias, source = None, None
        if i % 7 == 0:
            alias, source = f"OPER{i}", "manual"
        elif i % 3 == 0:
            alias, source = f"REC{i}", "recorder"
        rows.append(
            {"system_id": alpha.id, "radio_id": 3_000_000 + i, "alias": alias, "alias_source": source}
        )
    for i in (n - 1, n - 2):
        rows.append({"system_id": alpha.id, "radio_id": 3_000_000 + i, "home_system_id": 0x2B})
    session.execute(insert(Radio), rows)
    session.commit()
    return {"alpha": alpha.id, "north": north.id}


def _bulk_list(n: int) -> bytes:
    """One row per radio, a second (the full alias, a later date, an unknown site) for every
    5th, and a row for a radio this archive never heard."""
    lines = ["radio_id,alias,system,last_heard,site,tgid"]
    for i in range(n):
        lines.append(f"{3_000_000 + i},U{i:06d},ALPHA,2026-10-0{1 + i % 5},NORTH,{1100 + i % 4}")
        if i % 5 == 0:
            lines.append(f"{3_000_000 + i},U{i:06d}FULL,ALPHA,2026-10-09,EAST,1199")
    lines.append("3999999,NEVER,ALPHA,2026-10-01,NORTH,1100")
    return ("\n".join(lines) + "\n").encode()


def _snapshot(session) -> dict[str, object]:  # noqa: ANN001
    """Everything a commit / revert writes, keyed by radio number rather than row ids."""
    session.expire_all()
    number = dict(session.execute(select(Radio.id, Radio.radio_id)).tuples().all())

    def key(pk: int) -> tuple[int, int]:
        return (number.get(pk, -1), pk)

    radios = list(
        (key(r.id), r.alias, r.alias_source, r.alias_confidence, r.alias_updated_at, r.alias_batch_id)
        for r in session.scalars(select(Radio))
    )
    radios.sort(key=repr)
    candidates = list(
        (
            key(c.radio_pk),
            c.source,
            c.value,
            c.sightings,
            c.first_seen_at,
            c.last_seen_at,
            c.confidence,
            c.batch_id,
        )
        for c in session.scalars(select(RadioAliasCandidate))
    )
    candidates.sort(key=repr)
    sightings = list(
        (
            key(s.radio_pk),
            s.source,
            s.site_id,
            s.site_text,
            s.tgid,
            s.wacn,
            s.count,
            s.first_at,
            s.last_at,
            s.batch_id,
        )
        for s in session.scalars(select(RadioSighting))
    )
    sightings.sort(key=repr)

    def body(raw: str | None) -> str | None:
        if raw is None or not raw.startswith("{"):
            return raw
        import json

        return json.dumps({k: v for k, v in json.loads(raw).items() if k != "id"}, sort_keys=True)

    changes = list(
        (key(c.radio_pk), c.batch_id, c.field, c.old_value, body(c.new_value))
        for c in session.scalars(select(RadioImportChange))
    )
    changes.sort(key=repr)
    kinds = sorted(
        session.execute(select(ActivityEvent.kind, func.count()).group_by(ActivityEvent.kind)).tuples().all()
    )
    batches = []
    for b in session.scalars(select(RadioImportBatch).order_by(RadioImportBatch.id)):
        report = b.report or {}
        commit = {
            k: report.get("commit", {}).get(k)
            for k in ("radios_changed", "alias_decisions", "candidates", "sightings")
        }
        revert = {k: v for k, v in (report.get("revert") or {}).items() if k in rc.RevertResult(0).as_dict()}
        batches.append((b.id, b.status, commit, revert, "progress" in report))
    return {
        "radios": radios,
        "candidates": candidates,
        "sightings": sightings,
        "changes": changes,
        "activity": kinds,
        "batches": batches,
    }


BULK = 60
BULK_MAP = {"ALPHA": "Alpha Net"}


def _bulk_batch(session, n: int = BULK) -> int:  # noqa: ANN001
    _bulk_archive(session, n)
    return _dry_run(session, _bulk_list(n), system_map=BULK_MAP)


def _planned(session, batch_id: int, outcome: str | None = None) -> list[int]:  # noqa: ANN001
    """The radio rows a batch's reviewed report names (with that alias outcome), ascending."""
    report = session.get(RadioImportBatch, batch_id).report
    at, out = report["row_columns"].index("radio_pk"), report["row_columns"].index("outcome")
    return sorted(
        {r[at] for r in report["row_detail"] if r[at] is not None and (outcome is None or r[out] == outcome)}
    )


def _without(rows: list, pk: int) -> list:
    return [r for r in rows if r[0][1] != pk]


def _one_transaction(session) -> tuple[dict, dict, dict]:  # noqa: ANN001
    """(before, after commit, after revert) with ``chunk=None``: the reference result."""
    batch_id = _bulk_batch(session)
    before = _snapshot(session)
    _commit(session, batch_id, chunk=None)
    committed = _snapshot(session)
    rc.revert(session, batch_id, by="tests", chunk=None)
    session.commit()
    return before, committed, _snapshot(session)


def test_a_chunked_commit_and_revert_equal_one_transaction(session) -> None:  # noqa: ANN001
    before, committed, reverted = _one_transaction(session)
    assert committed["batches"][0][2]["radios_changed"] > 20  # the list really changed things
    assert {r[1:] for r in reverted["radios"]} == {r[1:] for r in before["radios"]}

    for chunk in (7, 250):
        _reset(session)
        batch_id = _bulk_batch(session)
        result = _commit(session, batch_id, chunk=chunk)
        assert _snapshot(session) == committed, chunk
        assert result.as_dict()["radios_changed"] == committed["batches"][0][2]["radios_changed"]
        report = session.get(RadioImportBatch, batch_id).report
        planned = len({row[report["row_columns"].index("radio_pk")] for row in report["row_detail"]} - {None})
        assert report["commit"]["chunks"] == -(-planned // chunk)
        rc.revert(session, batch_id, by="tests", chunk=chunk)
        session.commit()
        assert _snapshot(session) == reverted, chunk
        assert session.get(RadioImportBatch, batch_id).report["revert"]["chunks"] == -(-planned // chunk)


class _Crash(Exception):
    pass


def _crash_on(monkeypatch, name: str, call: int, before=None) -> list[int]:  # noqa: ANN001
    """Make ``rc.<name>`` (a chunk step) raise on its ``call``-th call, as a killed process
    would stop mid-transaction; ``before`` runs first on that call."""
    real = getattr(rc, name)
    calls: list[int] = []

    def wrapper(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls.append(len(args[2]))
        if len(calls) == call:
            if before is not None:
                before()
            else:
                raise _Crash
        return real(*args, **kwargs)

    monkeypatch.setattr(rc, name, wrapper)
    return calls


def test_an_interrupted_commit_resumes_where_it_stopped(session, monkeypatch) -> None:  # noqa: ANN001
    _, committed, _ = _one_transaction(session)
    _reset(session)
    batch_id = _bulk_batch(session)
    hooks: list[int] = []
    monkeypatch.setitem(rc.COMMIT_HOOKS, "count", lambda s, b, **_: hooks.append(b.id))

    _crash_on(monkeypatch, "_apply_chunk", 3)
    with pytest.raises(_Crash):
        rc.commit(session, batch_id, by="tests", chunk=10)
    session.rollback()
    session.expire_all()
    batch = session.get(RadioImportBatch, batch_id)
    progress = batch.report["progress"]
    assert batch.status == "dry_run" and progress["state"] == rc.COMMITTING
    assert (progress["radios_done"], progress["chunks"]) == (20, 2)
    changed = set(
        session.scalars(select(RadioImportChange.radio_pk).where(RadioImportChange.batch_id == batch_id))
    )
    assert changed and max(changed) == progress["cursor"]  # chunks 1-2 stand, chunk 3 rolled back
    assert hooks == []
    # a second list with the same file cannot slip in while this one is part way
    again = _dry_run(session, _bulk_list(BULK), system_map=BULK_MAP)
    with pytest.raises(rc.DuplicateImport):
        rc.commit(session, again)
    session.rollback()
    session.delete(session.get(RadioImportBatch, again))
    session.commit()
    # an operator edits a radio the commit already did: not drift, it is the batch's own write
    done = session.get(Radio, min(changed))
    apply_alias(session, done, "OPERATOR NOW", source="manual")
    session.commit()

    monkeypatch.undo()
    monkeypatch.setitem(rc.COMMIT_HOOKS, "count", lambda s, b, **_: hooks.append(b.id))
    resumed = _commit(session, batch_id, chunk=10)
    assert hooks == [batch_id]  # the hooks run once, at the end
    report = session.get(RadioImportBatch, batch_id).report
    assert "progress" not in report and report["commit"]["resumed"] == 1
    snap, want = _snapshot(session), dict(committed)
    # the operator's edit is the one difference from a run that was never interrupted
    edited = [r for r in snap["radios"] if r[0][1] == done.id]
    assert edited[0][1:3] == ("OPERATOR NOW", "manual")
    assert [r for r in snap["radios"] if r[0][1] != done.id] == [
        r for r in want["radios"] if r[0][1] != done.id
    ]
    for name in ("candidates", "sightings", "changes"):
        assert [x for x in snap[name] if x[0][1] != done.id] == [
            x for x in want[name] if x[0][1] != done.id
        ], name
    assert resumed.radios_changed == committed["batches"][0][2]["radios_changed"]
    assert snap["batches"][0][2] == committed["batches"][0][2]


def test_a_resumed_commit_rechecks_the_rest_for_drift_and_a_partial_commit_reverts(
    session, monkeypatch
) -> None:  # noqa: ANN001
    batch_id = _bulk_batch(session)
    before = _snapshot(session)
    _crash_on(monkeypatch, "_apply_chunk", 2)
    with pytest.raises(_Crash):
        rc.commit(session, batch_id, by="tests", chunk=10)
    session.rollback()
    monkeypatch.undo()
    cursor = session.get(RadioImportBatch, batch_id).report["progress"]["cursor"]
    # an operator edits a radio the commit has not reached yet: the reviewed plan is stale
    later = session.get(Radio, next(pk for pk in _planned(session, batch_id, "applied") if pk > cursor))
    apply_alias(session, later, "OPERATOR", source="manual")
    session.commit()
    with pytest.raises(rc.PlanDrift) as caught:
        rc.commit(session, batch_id, by="tests", chunk=10)
    session.rollback()
    assert caught.value.detail["progress"]["radios_done"] == 10
    assert "10 of" in str(caught.value) and "revert" in str(caught.value)
    assert [r["radio_pk"] for r in caught.value.detail["reviewed"]] == [later.id]

    result = _revert(session, batch_id)  # a commit that stopped part way reverts
    assert result.aliases_kept == 0
    snap = _snapshot(session)
    assert [r for r in snap["radios"] if r[0][1] != later.id] == [
        r for r in before["radios"] if r[0][1] != later.id
    ]
    assert _without(snap["candidates"], later.id) == before["candidates"] and snap["sightings"] == []
    batch = session.get(RadioImportBatch, batch_id)
    assert batch.status == "reverted" and "progress" not in batch.report
    assert batch.report["revert"]["partial_commit"]["radios_done"] == 10


def test_a_concurrent_write_mid_commit_stops_it_without_writing_past_the_plan(session, monkeypatch) -> None:  # noqa: ANN001
    from app.db import SessionLocal

    batch_id = _bulk_batch(session)
    before = _snapshot(session)
    target = session.get(Radio, _planned(session, batch_id, "applied")[-1])  # in the last chunk

    def operator_edit() -> None:  # between chunks 1 and 2, in its own transaction
        other = SessionLocal()
        try:
            apply_alias(other, other.get(Radio, target.id), "ON THE AIR", source="talker")
            other.commit()
        finally:
            other.close()

    real = rc._apply_chunk
    calls: list[int] = []

    def wrapper(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        calls.append(1)
        if len(calls) == 2:
            operator_edit()
        return real(*args, **kwargs)

    monkeypatch.setattr(rc, "_apply_chunk", wrapper)
    with pytest.raises(rc.PlanDrift) as caught:
        rc.commit(session, batch_id, by="tests", chunk=50)
    session.rollback()
    assert caught.value.detail["now"][0]["radio_pk"] == target.id
    assert caught.value.detail["progress"]["radios_done"] == 50
    batch = session.get(RadioImportBatch, batch_id)
    assert batch.report["progress"]["cursor"] < target.id
    assert session.scalar(select(func.count()).where(RadioImportChange.radio_pk >= target.id)) == 0

    monkeypatch.undo()
    _revert(session, batch_id)
    snap = _snapshot(session)
    assert [r for r in snap["radios"] if r[0][1] != target.id] == [
        r for r in before["radios"] if r[0][1] != target.id
    ]
    assert session.get(Radio, target.id).alias == "ON THE AIR"


def test_an_interrupted_revert_resumes_and_keeps_later_edits(session, monkeypatch) -> None:  # noqa: ANN001
    batch_id = _bulk_batch(session)
    before = _snapshot(session)
    _commit(session, batch_id, chunk=10)
    applied = list(
        session.scalars(
            select(RadioImportChange.radio_pk)
            .where(RadioImportChange.batch_id == batch_id, RadioImportChange.field == "alias")
            .order_by(RadioImportChange.radio_pk)
        )
    )
    late = session.get(Radio, applied[-1])  # in the last chunk
    apply_alias(session, late, "MANUAL LATER", source="manual")
    session.commit()

    _crash_on(monkeypatch, "_revert_chunk", 3)
    with pytest.raises(_Crash):
        rc.revert(session, batch_id, by="tests", chunk=10)
    session.rollback()
    monkeypatch.undo()
    batch = session.get(RadioImportBatch, batch_id)
    assert batch.status == "committed" and batch.report["progress"]["state"] == rc.REVERTING
    assert batch.report["progress"]["radios_done"] == 20
    with pytest.raises(rc.ImportStateError, match="being reverted"):
        rc.commit(session, batch_id)
    session.rollback()
    assert rc.find_duplicate(session, batch) is None  # a batch on its way out is not a duplicate

    result = _revert(session, batch_id)
    assert result.aliases_kept == 1  # the later manual edit
    snap = _snapshot(session)
    assert session.get(Radio, late.id).alias == "MANUAL LATER"
    assert [r for r in snap["radios"] if r[0][1] != late.id] == [
        r for r in before["radios"] if r[0][1] != late.id
    ]
    assert snap["sightings"] == [] and _without(snap["candidates"], late.id) == before["candidates"]
    batch = session.get(RadioImportBatch, batch_id)
    assert batch.status == "reverted" and batch.report["revert"]["resumed"] == 1
    assert session.scalar(select(func.count()).where(ActivityEvent.kind == "radio.import_reverted")) == 1


def test_each_chunk_locks_its_radios_in_radio_id_order_and_no_more(session) -> None:  # noqa: ANN001
    """§5.2b: ingest takes radio rows in ascending ``radio_id``; a chunk must too, and only
    ``FOR NO KEY UPDATE`` so a call insert's foreign-key ``FOR KEY SHARE`` never waits."""
    from tests.test_lock_order import sql_log

    batch_id = _bulk_batch(session)
    with sql_log() as statements:
        _commit(session, batch_id, chunk=10)
        rc.revert(session, batch_id, by="tests", chunk=10)
        session.commit()
    transactions: list[list[str]] = [[]]
    for sql in statements:
        if sql == "-- END --":
            transactions.append([])
        else:
            transactions[-1].append(" ".join(sql.lower().split()))
    locking = 0
    for tx in transactions:
        radio_locks = [
            s for s in tx if "from radios" in s and " for " in s and "update" in s.split(" for ")[-1]
        ]
        assert len(radio_locks) <= 1, radio_locks  # one ordered statement per transaction
        for sql in radio_locks:
            assert "order by radios.radio_id, radios.id" in sql
            assert sql.endswith("for no key update")
            locking += 1
    report = session.get(RadioImportBatch, batch_id).report
    assert locking == report["commit"]["chunks"] + report["revert"]["chunks"] >= 2 * (BULK // 10)


def _timed(session, n: int, chunk: int | None) -> dict[str, float]:  # noqa: ANN001
    """Commit then revert ``n`` synthetic radios; the longest transaction that held radio
    locks, and the totals."""
    import time

    from sqlalchemy import event

    from app.db import engine

    _reset(session)
    batch_id = _bulk_batch(session, n)
    spans: list[float] = []
    opened: list[float] = []

    def begin(conn) -> None:  # noqa: ANN001
        opened.append(time.perf_counter())

    def end(conn) -> None:  # noqa: ANN001
        if opened:
            spans.append(time.perf_counter() - opened.pop())

    event.listen(engine, "begin", begin)
    event.listen(engine, "commit", end)
    try:
        started = time.perf_counter()
        _commit(session, batch_id, chunk=chunk)
        commit_total = time.perf_counter() - started
        commit_spans = list(spans)
        spans.clear()
        started = time.perf_counter()
        _revert(session, batch_id) if chunk else (rc.revert(session, batch_id, chunk=None), session.commit())
        revert_total = time.perf_counter() - started
    finally:
        event.remove(engine, "begin", begin)
        event.remove(engine, "commit", end)
    report = session.get(RadioImportBatch, batch_id).report
    return {
        "radios": n,
        "chunk": chunk or 0,
        "commit_total_s": round(commit_total, 2),
        # the first transaction plans the list (no radio locks), the last runs the hooks
        "commit_max_chunk_lock_s": report["commit"].get("max_chunk_seconds", commit_total),
        "commit_max_tx_s": round(max(commit_spans), 2),
        "revert_total_s": round(revert_total, 2),
        "revert_max_chunk_lock_s": report["revert"].get("max_chunk_seconds", revert_total),
        "revert_max_tx_s": round(max(spans), 2),
    }


def test_no_chunk_holds_radio_locks_for_long(session) -> None:  # noqa: ANN001
    """The point of chunking.  1,500 radios here; ``KEYUP_IMPORT_TIMING=5000,7000`` runs the
    sizes docs/RADIO_IMPORT.md quotes (and the one-transaction baseline) and prints them."""
    import os

    sizes = [int(s) for s in os.environ.get("KEYUP_IMPORT_TIMING", "").split(",") if s.strip()]
    for n in sizes or [1500]:
        timing = _timed(session, n, rc.CHUNK_RADIOS)
        print(f"\nchunked   {timing}")  # noqa: T201
        assert timing["commit_max_chunk_lock_s"] < 5 and timing["revert_max_chunk_lock_s"] < 5
        # far below the whole run: the lock time no longer grows with the list
        assert timing["commit_max_chunk_lock_s"] < timing["commit_total_s"] / 3
        assert timing["revert_max_chunk_lock_s"] < timing["revert_total_s"] / 3
        if sizes:
            print(f"one tx    {_timed(session, n, None)}")  # noqa: T201
