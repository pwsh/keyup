"""P3 radio alias import, dry run (``app.ingest.radio_alias_import``).

* the three adapters on synthetic fixtures: hex WACN/NETSYS/NAC, both date spellings, the
  1980 placeholder, blank talkgroups, ``0x`` ids, the sdrtrunk list name;
* matching: exact form, NETSYS tie-break, ambiguous, never across systems, never creating
  a radio the archive has not heard;
* the alias rule evaluated without writing (and carried forward inside one batch);
* a dry run writes exactly one ``radio_import_batches`` row and nothing else;
* the report's sections and the per-row CSV.

Every alias and id here is synthetic.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text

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
from tests.conftest import FIXTURES, requires_db

UTC_ZONE = ZoneInfo("UTC")
SIGHTING = FIXTURES / "radio_alias_sighting.csv"
GENERIC = FIXTURES / "radio_alias_generic.csv"
PLAYLIST = FIXTURES / "radio_alias_playlist.xml"
SYSTEM_MAP = {"ALPHA": "Alpha Net", "BETA": "skip"}


def _records(path: Path) -> tuple[str, list[imp.AliasRecord]]:
    return imp.read_records(path.read_bytes(), filename=path.name, tz=UTC_ZONE)


def _by_line(records: list[imp.AliasRecord]) -> dict[int, imp.AliasRecord]:
    return {r.line_no: r for r in records}


# ---- adapters (no database) ------------------------------------------------------------


def test_formats_are_detected_from_content() -> None:
    assert imp.detect_format(SIGHTING.read_bytes()) == "sighting_csv"
    assert imp.detect_format(GENERIC.read_bytes()) == "generic_csv"
    assert imp.detect_format(PLAYLIST.read_bytes()) == "sdrtrunk_xml"
    assert imp.detect_format(b"\xef\xbb\xbf" + SIGHTING.read_bytes()) == "sighting_csv"  # BOM
    with pytest.raises(ValueError, match="unrecognised"):
        imp.detect_format(b"tgid,alias\n1,X\n", "list.csv")
    with pytest.raises(ValueError, match="not an sdrtrunk"):
        imp.detect_format(b"<html></html>")
    with pytest.raises(ValueError, match="unknown format"):
        imp.read_records(SIGHTING.read_bytes(), fmt="unitrunker")


def test_the_sighting_csv_reads_hex_dates_sites_and_placeholders() -> None:
    fmt, records = _records(SIGHTING)
    assert fmt == "sighting_csv"
    rows = _by_line(records)
    first = rows[2]
    assert (first.radio_id, first.alias, first.system_hint) == (1000001, "UNIT_A1", "ALPHA")
    # Hex, not decimal: BEE01 / 1A / 01A.
    assert (first.wacn, first.home_system, first.nac) == (0xBEE01, 0x1A, 0x1A)
    assert first.last_heard == datetime(2026, 10, 24, 19, 51, tzinfo=UTC)
    assert (first.site_text, first.site_name) == ("NORTH", "ALPHA - NORTH")
    assert first.tgid == 1101
    assert first.control_freq_hz == 851_012_500
    assert first.confidence == "head7" and first.reject is None

    second = rows[3]  # M/D/YYYY, blank talkgroup, NAC without the leading zero
    assert second.last_heard == datetime(2026, 10, 20, tzinfo=UTC)
    assert second.tgid is None
    assert second.nac == 0x1A and second.control_freq_hz == 851_012_500
    assert second.confidence == "unknown"  # longer than seven characters

    placeholder = rows[4]  # 1/1/1980 is "never heard", not a date
    assert placeholder.last_heard is None and placeholder.reject == "null_date"
    assert rows[5].reject == "bad_id"
    assert rows[6].reject == "corrupt_text"
    assert rows[8].reject == "empty_alias"
    assert rows[7].system_hint == "BETA"


def test_the_sighting_csv_reads_a_local_date_in_the_archive_zone() -> None:
    _, records = imp.read_records(SIGHTING.read_bytes(), tz=ZoneInfo("America/Winnipeg"))
    assert _by_line(records)[2].last_heard == datetime(2026, 10, 25, 0, 51, tzinfo=UTC)


def test_bad_hex_rejects_the_row() -> None:
    header = ",".join(c.upper() for c in imp.SIGHTING_COLUMNS)
    data = f"{header}\n2026/10/24 19:51,ALPHA,N,,1000001,UNIT_A1,1,XYZ,1A,1A,,\n".encode()
    _, records = imp.read_records(data, tz=UTC_ZONE)
    assert records[0].reject == "bad_hex"


def test_the_generic_csv_reads_decimal_hex_ids_and_iso_dates() -> None:
    fmt, records = _records(GENERIC)
    assert fmt == "generic_csv"
    rows = _by_line(records)
    full = rows[2]
    assert (full.radio_id, full.alias, full.wacn, full.home_system) == (1000001, "UNIT_A1_FULL", 0xBEE01, 26)
    assert full.unit_id == "E1" and full.site_text == "NORTH" and full.tgid == 1101
    assert full.last_heard == datetime(2026, 10, 24, 19, 51, tzinfo=UTC)
    assert rows[3].radio_id == 1000002 and rows[3].system_hint is None  # 0x0F4242
    assert rows[4].reject == "bad_date"


def test_the_sdrtrunk_playlist_gives_radio_ids_and_the_list_name() -> None:
    fmt, records = _records(PLAYLIST)
    assert fmt == "sdrtrunk_xml"
    assert [(r.radio_id, r.alias, r.system_hint) for r in records] == [
        (1000001, "UNIT_A1", "ALPHA"),
        (1000002, "UNIT_A2", "ALPHA"),
    ]  # the talkgroup and the DMR id are not radio aliases
    assert all(r.confidence == "unknown" for r in records)


@pytest.mark.parametrize(
    ("rows", "wacn", "home", "expected"),
    [
        ([], 1, 2, ("not_heard", [])),
        ([(5, 0, 0)], 0xBEE01, 26, ("matched", [5])),
        ([(5, 0, 0), (6, 0xBEE01, 26)], 0xBEE01, 26, ("matched", [6])),
        ([(5, 0xBEE01, 30), (6, 0xBEE01, 26)], 0xBEE01, 26, ("matched", [6])),
        ([(5, 0xBEE01, 30), (6, 0, 26)], 0xBEE01, 26, ("matched", [6])),  # NETSYS tie-break
        ([(5, 0xBEE01, 30), (6, 0xBEE01, 31)], 0xBEE01, 26, ("ambiguous", [5, 6])),
        ([(5, 0xBEE01, 30), (6, 0xBEE01, 31)], None, None, ("ambiguous", [5, 6])),
        ([(5, 0, 0), (6, 0xBEE01, 31)], None, None, ("matched", [5])),  # bare joins bare
    ],
)
def test_match_rows(rows, wacn, home, expected) -> None:  # noqa: ANN001
    assert imp.match_rows(rows, wacn=wacn, home_system=home) == expected


# ---- planning against the archive -------------------------------------------------------


def _archive(session) -> dict[str, int]:  # noqa: ANN001
    alpha = System(name="Alpha Net")
    beta = System(name="Beta Net")
    session.add_all([alpha, beta])
    session.flush()
    session.add_all(
        [
            Site(system_id=alpha.id, name="North"),
            Talkgroup(system_id=alpha.id, tgid=1101, alias="TG A"),
        ]
    )
    radios = {
        # a recorder's alias that the import's "head7" value can replace
        "a1": Radio(system_id=alpha.id, radio_id=1000001, alias="OLD_A1", alias_source="recorder"),
        # an operator's alias: never replaced
        "a2": Radio(system_id=alpha.id, radio_id=1000002, alias="MANUAL_A2", alias_source="manual"),
        # two qualified spellings of one id: NETSYS 0x1A picks the second
        "a8x": Radio(system_id=alpha.id, radio_id=1000008, wacn=0xBEE01, home_system_id=0x30),
        "a8": Radio(system_id=alpha.id, radio_id=1000008, wacn=0xBEE01, home_system_id=0x1A),
        # the same number on another system: never touched by an ALPHA row
        "b1": Radio(system_id=beta.id, radio_id=1000001, alias="BETA_ONE", alias_source="talker"),
    }
    session.add_all(radios.values())
    session.commit()
    return {"alpha": alpha.id, "beta": beta.id, **{k: r.id for k, r in radios.items()}}


def _counts(session) -> dict[str, int]:  # noqa: ANN001
    return {
        model.__tablename__: session.scalar(select(func.count()).select_from(model))
        for model in (Radio, RadioAliasCandidate, RadioSighting, ActivityEvent, RadioImportChange, RadioImportBatch)
    }


def _plan(session, path: Path = SIGHTING, system_map: dict[str, str] = SYSTEM_MAP):  # noqa: ANN001, ANN202
    fmt, records = _records(path)
    return imp.plan(
        session, records, source_format=fmt, system_map=system_map, now=datetime(2026, 11, 1, tzinfo=UTC)
    )


@requires_db
def test_the_plan_matches_skips_rejects_and_never_creates(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    result = _plan(session)
    rows = {row.record.line_no: row for row in result.rows}

    assert rows[2].status == "matched" and [d[0] for d in rows[2].decisions] == [ids["a1"]]
    # The seven-character list value extends nothing here, but outranks the recorder's.
    assert rows[2].decisions[0][1:3] == ("applied", "higher_rank")
    assert rows[2].site_known is True and rows[2].tgid_known is True
    # An operator's alias is kept; the list's goes in as a candidate on commit.
    assert rows[3].decisions[0][1:3] == ("kept", "manual_lock")
    assert rows[3].site_known is False  # SOUTH is not a site keyup knows
    # BETA is mapped to skip: its 1000001 never reaches either system's radio.
    assert rows[7].status == "skipped" and rows[7].decisions == []
    assert rows[9].status == "not_heard" and rows[9].reason == "not_heard_by_this_archive"
    assert rows[9].site_known is False and rows[9].tgid_known is False
    assert rows[10].status == "rejected" and rows[10].reason == "unmapped_system"  # GAMMA
    assert rows[11].status == "matched" and rows[11].decisions[0][0] == ids["a8"]  # NETSYS
    assert rows[11].site_known is True  # matched through Name ("ALPHA - NORTH")
    for line, reason in {4: "null_date", 5: "bad_id", 6: "corrupt_text", 8: "empty_alias"}.items():
        assert (rows[line].status, rows[line].reason) == ("rejected", reason)


@requires_db
def test_records_never_cross_systems(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    result = _plan(session, system_map={"ALPHA": "Alpha Net", "BETA": "Beta Net"})
    rows = {row.record.line_no: row for row in result.rows}
    assert [d[0] for d in rows[2].decisions] == [ids["a1"]]
    assert [d[0] for d in rows[7].decisions] == [ids["b1"]]
    # The list's on-air-ranked BETA alias is a talker's: an import is a candidate only.
    assert rows[7].decisions[0][1:3] == ("candidate_only", "lower_rank")
    assert (rows[2].system_id, rows[7].system_id) == (ids["alpha"], ids["beta"])
    alpha_pks = {d[0] for row in result.rows if row.system_id == ids["alpha"] for d in row.decisions}
    assert ids["b1"] not in alpha_pks


@requires_db
def test_an_unknown_system_target_is_refused(session) -> None:  # noqa: ANN001
    _archive(session)
    with pytest.raises(ValueError, match="names no system"):
        _plan(session, system_map={"ALPHA": "Nowhere Net"})
    # The numeric id of a system works as a target too.
    alpha = session.scalar(select(System.id).where(System.name == "Alpha Net"))
    result = _plan(session, system_map={"ALPHA": str(alpha)})
    assert any(row.status == "matched" for row in result.rows)


@requires_db
def test_ambiguous_rows_are_all_proposed_and_flagged(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    data = b"radio_id,alias,system\n1000008,UNIT_A8,ALPHA\n"
    fmt, records = imp.read_records(data, tz=UTC_ZONE)
    result = imp.plan(session, records, source_format=fmt, system_map={"ALPHA": "Alpha Net"})
    (row,) = result.rows
    assert row.status == "ambiguous"
    assert sorted(d[0] for d in row.decisions) == sorted([ids["a8x"], ids["a8"]])


@requires_db
def test_decisions_carry_forward_inside_one_list(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    # The second row extends the first (seven characters, so maybe cut): a commit would
    # apply both in order, so the dry run shows both.
    data = b"radio_id,alias,system,last_heard\n1000001,UNIT_A1,ALPHA,2026-10-01\n1000001,UNIT_A1_MORE,ALPHA,2026-10-02\n"
    fmt, records = imp.read_records(data, tz=UTC_ZONE)
    result = imp.plan(session, records, source_format=fmt, system_map={"ALPHA": "Alpha Net"})
    first, second = result.rows
    assert first.decisions[0][:3] == (ids["a1"], "applied", "higher_rank")
    assert second.decisions[0][1:5] == ("applied", "truncation_extension", "UNIT_A1", "import")


@requires_db
def test_the_wildcard_maps_rows_with_no_system(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    result = _plan(session, GENERIC, system_map={"ALPHA": "Alpha Net", "*": "Alpha Net"})
    rows = {row.record.line_no: row for row in result.rows}
    assert rows[3].decisions[0][0] == ids["a2"]
    assert rows[4].reason == "bad_date"
    without = _plan(session, GENERIC, system_map={"ALPHA": "Alpha Net"})
    assert {row.record.line_no: row for row in without.rows}[3].reason == "unmapped_system"


@requires_db
def test_a_playlist_plans_like_any_list(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    result = _plan(session, PLAYLIST, system_map={"ALPHA": "Alpha Net"})
    assert [(row.status, row.decisions[0][0]) for row in result.rows] == [
        ("matched", ids["a1"]),
        ("matched", ids["a2"]),
    ]


@requires_db
def test_a_dry_run_writes_only_the_batch_row(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    before = _counts(session)
    aliases = dict(session.execute(select(Radio.id, Radio.alias)).all())
    seen = dict(session.execute(select(Radio.id, Radio.last_seen_at)).all())

    result = _plan(session)
    batch = imp.create_dry_run_batch(
        session,
        result,
        sha256="0" * 64,
        filename="list.csv",
        origin="external monitor, test county",
        created_by="tests",
    )
    session.commit()
    session.expire_all()

    after = _counts(session)
    assert after.pop("radio_import_batches") == before.pop("radio_import_batches") + 1
    assert after == before  # no radio created, no candidate, sighting, activity or change
    assert dict(session.execute(select(Radio.id, Radio.alias)).all()) == aliases
    assert dict(session.execute(select(Radio.id, Radio.last_seen_at)).all()) == seen
    assert session.get(Radio, ids["a1"]).alias_source == "recorder"

    stored = session.get(RadioImportBatch, batch.id)
    assert (stored.status, stored.origin, stored.rows, stored.source_format) == (
        "dry_run",
        "external monitor, test county",
        10,
        "sighting_csv",
    )
    assert stored.system_map == SYSTEM_MAP
    # status is constrained
    with pytest.raises(Exception, match="ck_radio_import_batches_status"):
        session.execute(text("UPDATE radio_import_batches SET status = 'applied'"))
        session.flush()
    session.rollback()


@requires_db
def test_the_report_counts_every_section(session) -> None:  # noqa: ANN001
    _archive(session)
    result = _plan(session)
    report = imp.build_report(session, result, origin="external list")

    assert report["origin"] == "external list"
    assert report["rows"]["read"] == 10
    assert report["rows"]["rejected_by_reason"] == {
        "bad_id": 1,
        "corrupt_text": 1,
        "empty_alias": 1,
        "null_date": 1,
        "unmapped_system": 1,
    }
    assert report["rows"]["skipped_by_system"] == {"BETA": 1}
    # the names the map left out, for the admin UI's system-map editor (T11)
    assert report["rows"]["unmapped_by_system"] == {"GAMMA": 1}
    assert report["match"] == {"matched": 3, "not_heard": 1, "ambiguous": 0, "radios": 3}
    outcomes = report["alias"]["by_outcome"]
    assert outcomes["applied"] == 2 and outcomes["kept_manual"] == 1
    assert report["would_change"] == {
        "radio_aliases": 2,
        "alias_candidates": 3,
        "external_sightings": 3,
        "radios_created": 0,
    }
    assert report["numeric_only"] == {"count": 1, "radio_ids": [1000006]}
    assert {item["site"] for item in report["unknown_sites"]} == {"SOUTH", "NOWHERE"}
    assert report["unknown_talkgroups"] == [{"tgid": 9999, "rows": 1}]
    assert report["shared_aliases"]["count"] == 0
    preview = report["inference_preview"]  # P4 (T8) registered its hook; no rules here
    assert preview["available"] is True and preview["rules"] == 0 and preview["items"] == []
    assert report["county_prefix_mismatch"]["available"] is False  # the county rule is off
    control = report["control_channels"]
    assert control["available"] is True  # P7 (T10) registered its hook
    assert {t["control_frequency_hz"] for t in control["tuples"]} == {851_012_500}


@requires_db
def test_shared_aliases_are_listed(session) -> None:  # noqa: ANN001
    _archive(session)
    data = "radio_id,alias\n" + "".join(f"{1000100 + i},CONSOLE\n" for i in range(4))
    fmt, records = imp.read_records(data.encode(), tz=UTC_ZONE)
    result = imp.plan(
        session, records, source_format=fmt, system_map={"*": "Alpha Net"}, shared_alias_min=3
    )
    report = imp.build_report(session, result)
    assert report["shared_aliases"]["items"] == [{"alias": "CONSOLE", "radio_ids": 4}]
    assert report["match"]["not_heard"] == 4
    # *More than* the threshold, as the suspect-alias report counts: four ids at 4 are not.
    result = imp.plan(
        session, records, source_format=fmt, system_map={"*": "Alpha Net"}, shared_alias_min=4
    )
    assert imp.build_report(session, result)["shared_aliases"]["count"] == 0


@requires_db
def test_report_hooks_fill_their_section(session, monkeypatch) -> None:  # noqa: ANN001
    _archive(session)
    monkeypatch.setitem(imp.REPORT_HOOKS, "inference_preview", lambda _s, plan: {"rows": len(plan.rows)})
    report = imp.build_report(session, _plan(session))
    assert report["inference_preview"] == {"available": True, "rows": 10}


@requires_db
def test_the_report_csv_has_one_line_per_row_and_radio(session) -> None:  # noqa: ANN001
    ids = _archive(session)
    report = imp.build_report(session, _plan(session))
    lines = list(csv.reader(io.StringIO(imp.report_csv(report))))
    assert tuple(lines[0]) == imp.ROW_COLUMNS
    body = lines[1:]
    assert len(body) == 10  # no ambiguous rows here, so one line per list row
    first = dict(zip(imp.ROW_COLUMNS, body[0], strict=True))
    assert first["line_no"] == "2" and first["radio_pk"] == str(ids["a1"])
    assert (first["status"], first["outcome"], first["current_alias"]) == ("matched", "applied", "OLD_A1")
    assert first["confidence"] == "head7" and first["last_heard"].startswith("2026-10-24T19:51")
