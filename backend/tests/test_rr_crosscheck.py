"""P7 neighbour control-channel cross-check (``app.rr.crosscheck``).

* the list side, no database: hex NAC/NETSYS spellings group into one site, the majority
  CNTRL and its tie-break, rows that say nothing about a site, the accepted tuple shapes;
* each finding kind against synthetic ``sites`` / ``site_frequencies`` / ``adjacent_sites``
  / ``rr_sites`` rows, with the three keyup-side values side by side;
* the ``control_channels`` section of the import dry-run report, and nothing written;
* ``keyup sites crosscheck FILE`` in each format.

Every site name, frequency and identifier here is synthetic.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from typer.testing import CliRunner

from app.cli import app
from app.ingest import radio_alias_import as imp
from app.models import AdjacentSite, RadioImportBatch, RrSite, Site, SiteFrequency, System
from app.rr import crosscheck as xc
from tests.conftest import requires_db

HEADER = "Date,System,Site,Name,RadioID,Alias,Talkgroup,WACN,NETSYS,NAC,CNTRL,FREQ\n"

#: synthetic list: four sites with a control channel, one without
LIST = HEADER + "".join(
    [
        # NORTH, NAC 0x01A in three spellings; 851.0125 twice, 851.5 once
        "2026/10/24 19:51,ALPHA,NORTH,,1000001,UNIT_A1,,BEE01,1A,01A,851.0125,\n",
        "2026/10/24 19:52,ALPHA,NORTH,,1000002,UNIT_A2,,BEE01,1A,1A,851.012500,\n",
        "2026/10/24 19:53,ALPHA,North,,1000003,UNIT_A3,,BEE01,0x1A,0x01a,851.5,\n",
        # WEST: known only from a neighbour's announcement
        "2026/10/24 19:54,ALPHA,WEST,,1000004,UNIT_A4,,BEE01,2B,2B,852.0,\n",
        # EAST: keyup hears 853.0; RR still lists 853.5
        "2026/10/24 19:55,ALPHA,EAST,,1000005,UNIT_A5,,BEE01,3C,3C,853.0,\n",
        "2026/10/24 19:56,ALPHA,EAST,,1000006,UNIT_A6,,BEE01,3C,3C,853.0,\n",
        # FAR: RR knows it, keyup does not
        "2026/10/24 19:57,ALPHA,FAR,,1000007,UNIT_A7,,BEE01,4D,4D,854.0,\n",
        # SOUTH: no CNTRL on any row
        "2026/10/24 19:58,ALPHA,SOUTH,,1000008,UNIT_A8,,BEE01,5E,5E,,\n",
        # a corrupt hex cell: left out entirely
        "2026/10/24 19:59,ALPHA,NORTH,,1000009,UNIT_A9,,BEE01,1A,XYZ,859.0,\n",
        # BETA: another list system (for --system)
        "2026/10/24 20:00,BETA,EAST,,1000010,UNIT_B1,,BEE02,6F,6F,770.1,\n",
    ]
)


def _gathered(text: str = LIST, system: str | None = "ALPHA"):  # noqa: ANN202
    _, records = imp.read_records(text.encode(), fmt="sighting_csv", tz=ZoneInfo("UTC"))
    if system:
        records = [r for r in records if r.system_hint == system]
    return xc.gather(records)


# ---- the list side (no database) ----------------------------------------------------


def test_hex_nac_spellings_group_into_one_site() -> None:
    counts = _gathered()
    groups = {g.site_text.upper(): g for g in xc._aggregate(xc._normalise_tuples(counts))}
    north = groups["NORTH"]
    # 01A, 1A and 0x01a are all hex 0x1A (26), never decimal 1/10/... ; the bad-hex row is gone
    assert dict(north.nac) == {0x1A: 3}
    assert dict(north.netsys) == {0x1A: 3}
    assert dict(north.wacn) == {0xBEE01: 3}
    assert dict(north.control) == {851_012_500: 2, 851_500_000: 1}
    assert xc._majority(north.control) == 851_012_500
    assert dict(groups["SOUTH"].control) == {}
    assert set(groups) == {"NORTH", "WEST", "EAST", "FAR", "SOUTH"}


def test_the_majority_tie_goes_to_the_lowest_frequency() -> None:
    from collections import Counter

    assert xc._majority(Counter({852_000_000: 2, 851_000_000: 2, 853_000_000: 1})) == 851_000_000
    assert xc._majority(Counter()) is None


def test_every_tuple_shape_is_accepted() -> None:
    key = ("NORTH", 0xBEE01, 0x1A, 0x1A, 851_012_500)
    as_dict = {
        "site": "NORTH",
        "wacn": 0xBEE01,
        "system_id": 0x1A,
        "nac": 0x1A,
        "control_frequency_hz": 851_012_500,
        "rows": 4,
    }
    assert xc._normalise_tuples({key: 4}) == [(key, 4)]
    assert xc._normalise_tuples([(*key, 4)]) == [(key, 4)]
    assert xc._normalise_tuples([key]) == [(key, 1)]
    assert xc._normalise_tuples([as_dict]) == [(key, 4)]


# ---- against keyup (database) --------------------------------------------------------


def _keyup(session) -> dict[str, int]:  # noqa: ANN001
    alpha = System(name="Alpha Net", wacn=0xBEE01, system_id=0x99)
    session.add(alpha)
    session.flush()
    north = Site(system_id=alpha.id, name="North", nac=0x1A, rfss=1, site_number=1)
    east = Site(system_id=alpha.id, name="East", nac=0x3C, rfss=3, site_number=3)
    # WEST has no NAC of its own: found through the identity its neighbour announces
    west = Site(system_id=alpha.id, name="West", rfss=2, site_number=2)
    session.add_all([north, east, west])
    session.flush()
    session.add_all(
        [
            SiteFrequency(
                site_id=north.id, frequency_hz=851_012_500, role="primary_control", source="observed"
            ),
            SiteFrequency(
                site_id=north.id, frequency_hz=851_012_500, role="primary_control", source="radioreference"
            ),
            SiteFrequency(site_id=north.id, frequency_hz=851_500_000, role="voice", source="observed"),
            SiteFrequency(
                site_id=east.id, frequency_hz=853_000_000, role="primary_control", source="observed"
            ),
            AdjacentSite(
                site_id=north.id, system_id_p25=0x2B, rfss=2, site_number=2, control_frequency_hz=852_000_000
            ),
            AdjacentSite(
                site_id=north.id, system_id_p25=0x3C, rfss=3, site_number=3, control_frequency_hz=853_000_000
            ),
            RrSite(
                system_id=alpha.id, rr_site_id=1, nac=0x1A, name="North RR", control_frequency_hz=851_012_500
            ),
            RrSite(
                system_id=alpha.id, rr_site_id=3, nac=0x3C, name="East RR", control_frequency_hz=853_500_000
            ),
            RrSite(
                system_id=alpha.id, rr_site_id=4, nac=0x4D, name="Far RR", control_frequency_hz=854_000_000
            ),
        ]
    )
    session.commit()
    return {"alpha": alpha.id, "north": north.id, "east": east.id, "west": west.id}


def _by_site(findings: list[xc.Finding]) -> dict[str, xc.Finding]:
    return {(f.site or "").upper(): f for f in findings}


@requires_db
def test_each_finding_kind(session) -> None:  # noqa: ANN001
    ids = _keyup(session)
    findings = _by_site(xc.crosscheck_control_channels(session, _gathered()))
    assert set(findings) == {"NORTH", "WEST", "EAST", "FAR"}  # SOUTH has no CNTRL

    north = findings["NORTH"]
    assert north.kind == "agree" and north.disagrees_with == []
    assert (north.nac, north.system_id, north.wacn) == (0x1A, 0x1A, 0xBEE01)
    assert (north.list_control_hz, north.list_majority_rows, north.list_control_rows) == (851_012_500, 2, 3)
    assert [s["id"] for s in north.keyup_sites] == [ids["north"]] and north.keyup_sites[0]["match"] == "nac"
    # control roles only: the voice row is not a control channel
    assert {(r["frequency_hz"], r["source"]) for r in north.site_frequencies} == {
        (851_012_500, "observed"),
        (851_012_500, "radioreference"),
    }
    assert [r["control_frequency_hz"] for r in north.rr_sites] == [851_012_500]

    west = findings["WEST"]
    assert west.kind == "unknown_to_rr"
    assert [(s["id"], s["match"]) for s in west.keyup_sites] == [(ids["west"], "adjacent_identity")]
    assert [r["control_frequency_hz"] for r in west.adjacent_sites] == [852_000_000]
    assert west.site_frequencies == [] and west.rr_sites == []

    east = findings["EAST"]
    assert east.kind == "disagree" and east.disagrees_with == ["rr_sites"]
    assert [r["frequency_hz"] for r in east.site_frequencies] == [853_000_000]
    assert [r["control_frequency_hz"] for r in east.adjacent_sites] == [853_000_000]
    assert [r["control_frequency_hz"] for r in east.rr_sites] == [853_500_000]

    far = findings["FAR"]
    assert far.kind == "unknown_to_keyup"
    assert far.keyup_sites == [] and far.adjacent_sites == []
    assert [r["name"] for r in far.rr_sites] == ["Far RR"]


@requires_db
def test_a_keyup_disagreement_is_named(session) -> None:  # noqa: ANN001
    _keyup(session)
    text = HEADER + "2026/10/24 19:51,ALPHA,NORTH,,1,UNIT_X1,,BEE01,1A,1A,851.9,\n"
    (finding,) = xc.crosscheck_control_channels(session, _gathered(text))
    assert finding.kind == "disagree"
    assert finding.disagrees_with == ["site_frequencies", "rr_sites"]


@requires_db
def test_a_wacn_mismatch_does_not_match_a_site_by_nac(session) -> None:  # noqa: ANN001
    _keyup(session)
    text = HEADER + "2026/10/24 19:51,ALPHA,NORTH,,1,UNIT_X1,,BEE0F,1A,1A,851.0125,\n"
    (finding,) = xc.crosscheck_control_channels(session, _gathered(text))
    # no keyup site by NAC on another WACN; the RR cache (keyed by NAC only) still matches
    assert finding.keyup_sites == []
    assert finding.kind == "unknown_to_keyup"


@requires_db
def test_summary_and_csv(session) -> None:  # noqa: ANN001
    _keyup(session)
    counts = _gathered()
    findings = xc.crosscheck_control_channels(session, counts)
    summary = xc.summarise(findings, counts)
    assert summary["by_kind"] == {"agree": 1, "disagree": 1, "unknown_to_keyup": 1, "unknown_to_rr": 1}
    assert summary["sites_with_control"] == 4 and summary["sites_without_control"] == 1
    assert (summary["control_rows"], summary["majority_rows"]) == (7, 6)
    assert summary["unanimous_sites"] == 3

    lines = list(csv.DictReader(io.StringIO(xc.findings_csv(findings))))
    assert tuple(lines[0]) == xc.CSV_COLUMNS
    by_site = {line["site"].upper(): line for line in lines}
    assert by_site["NORTH"]["nac_hex"] == "01A" and by_site["NORTH"]["list_control_mhz"] == "851.0125"
    assert by_site["NORTH"]["list_other_mhz"] == "851.5"
    assert by_site["EAST"]["rr_sites_mhz"] == "853.5" and by_site["EAST"]["disagrees_with"] == "rr_sites"
    # the stored dicts render the same CSV as the findings
    assert xc.findings_csv([f.as_dict() for f in findings]) == xc.findings_csv(findings)


@requires_db
def test_the_dry_run_report_section(session) -> None:  # noqa: ANN001
    _keyup(session)
    _, records = imp.read_records(LIST.encode(), fmt="sighting_csv", tz=ZoneInfo("UTC"))
    plan = imp.plan(
        session, records, source_format="sighting_csv", system_map={"ALPHA": "Alpha Net", "BETA": "skip"}
    )
    assert imp.REPORT_HOOKS["control_channels"] is xc.report_section
    batch = imp.create_dry_run_batch(
        session, plan, sha256="0" * 64, filename="list.csv", origin=None, created_by=None
    )
    session.commit()

    section = session.get(RadioImportBatch, batch.id).report["control_channels"]  # JSON round trip
    assert section["available"] is True
    assert section["summary"]["by_kind"] == {
        "agree": 1,
        "disagree": 1,
        "unknown_to_keyup": 1,
        "unknown_to_rr": 1,
    }
    assert {f["site"].upper() for f in section["findings"]} == {"NORTH", "WEST", "EAST", "FAR"}
    # BETA was mapped to skip: its rows are not cross-checked
    assert 770_100_000 not in {t["control_frequency_hz"] for t in section["tuples"]}
    assert section["csv"].splitlines()[0] == ",".join(xc.CSV_COLUMNS)
    east = next(f for f in section["findings"] if f["site"] == "EAST")
    assert (east["nac_hex"], east["wacn_hex"]) == ("03C", "BEE01")
    # report only: nothing about sites changed
    assert session.scalar(select(func.count()).select_from(SiteFrequency)) == 4
    assert session.scalar(select(func.count()).select_from(RrSite)) == 3
    assert session.scalar(select(func.count()).select_from(AdjacentSite)) == 2


@requires_db
@pytest.mark.parametrize("fmt", ["text", "json", "csv"])
def test_the_cli(session, tmp_path: Path, fmt: str) -> None:  # noqa: ANN001
    _keyup(session)
    path = tmp_path / "list.csv"
    path.write_text(LIST)
    result = CliRunner().invoke(app, ["sites", "crosscheck", str(path), "--format", fmt, "--system", "alpha"])
    assert result.exit_code == 0, result.output
    if fmt == "json":
        payload = json.loads(result.stdout)
        assert payload["summary"]["by_kind"]["disagree"] == 1
        assert len(payload["findings"]) == 4
    elif fmt == "csv":
        assert len(list(csv.DictReader(io.StringIO(result.stdout)))) == 4
    else:
        assert "4 sites with a control channel" in result.stdout
        assert "disagrees with rr_sites" in result.stdout
    assert session.scalar(select(func.count()).select_from(SiteFrequency)) == 4


@requires_db
def test_the_cli_without_a_system_filter_includes_every_list_system(session, tmp_path: Path) -> None:  # noqa: ANN001
    _keyup(session)
    path = tmp_path / "list.csv"
    path.write_text(LIST)
    result = CliRunner().invoke(app, ["sites", "crosscheck", str(path), "--format", "json"])
    assert result.exit_code == 0, result.output
    sites = {(f["site"], f["nac_hex"], f["kind"]) for f in json.loads(result.stdout)["findings"]}
    # the BETA row's EAST is another network's site (WACN BEE02), not a vote on ALPHA's EAST
    assert ("EAST", "06F", "unknown_to_keyup") in sites and ("EAST", "03C", "disagree") in sites
    assert len(sites) == 5
    bad = CliRunner().invoke(app, ["sites", "crosscheck", str(path), "--format", "xml"])
    assert bad.exit_code != 0
