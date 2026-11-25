"""P8: the suspect-alias report (app.services.suspect_aliases, alias_quality predicates).

* the new per-value predicates as tables (no database);
* :func:`evaluate` over one synthetic radio per rule, plus the near misses each rule must
  leave alone; the county rule only with its setting on; the system filter;
* the CSV shape and its formula guard; the CLI.

Aliases are synthetic (``UNIT_A1`` and friends).  :func:`seed` is shared with
``tests/api/test_admin_suspect_aliases.py``.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from app.models import Radio, RadioAliasCandidate, System
from app.services import suspect_aliases as suspects
from app.services.alias_quality import (
    county_prefix_mismatch,
    equals_radio_id,
    find_test_keyword,
    parse_keywords,
)
from tests.conftest import requires_db

NOW = datetime.now(UTC).replace(microsecond=0)


def knobs(**overrides: object) -> SimpleNamespace:
    values = {
        "alias_promote_window_days": 90,
        "alias_promote_min_sightings": 3,
        "alias_promote_min_share": 0.8,
        "suspect_shared_alias_min": 2,
        "suspect_test_keywords": "TEST",
    }
    return SimpleNamespace(**(values | overrides))


# ---- predicates, no database -----------------------------------------------------------


@pytest.mark.parametrize(
    ("alias", "radio_id", "expected"),
    [
        ("1000004", 1000004, True),
        ("100-0004", 1000004, True),
        ("01000004", 1000004, True),
        ("1000005", 1000004, False),
        ("UNIT 1000004", 1000004, False),
        (None, 1000004, False),
        ("1000004", None, False),
    ],
)
def test_equals_radio_id(alias: str | None, radio_id: int | None, expected: bool) -> None:
    assert equals_radio_id(alias, radio_id) is expected


def test_keywords_parse_and_match_case_insensitively() -> None:
    words = parse_keywords(" test, Demo ,,TEST")
    assert words == ["test", "demo"]
    assert parse_keywords(["Bench"]) == ["bench"]
    assert parse_keywords("") == [] and parse_keywords(None) == []
    assert find_test_keyword("Test Radio", words) == "test"
    assert find_test_keyword("UNIT_DEMO2", words) == "demo"
    assert find_test_keyword("UNIT_A1", words) is None
    assert find_test_keyword(None, words) is None


@pytest.mark.parametrize(
    ("alias", "radio_id", "expected"),
    [
        ("52-E1", 5712345, "52"),
        ("52 MEDIC", 5712345, "52"),
        ("57-E1", 5712345, None),  # agrees
        ("911 DISP", 5712345, None),  # three digits: not a county prefix
        ("5212345", 5712345, None),  # a bare number is not a prefixed name
        ("52", 5712345, None),
        ("UNIT_A1", 5712345, None),
        ("52-E1", 123456, None),  # not a seven-digit id
    ],
)
def test_county_prefix_mismatch(alias: str, radio_id: int, expected: str | None) -> None:
    assert county_prefix_mismatch(alias, radio_id, 2) == expected


def test_the_county_settings_are_read_defensively() -> None:
    assert suspects.county_prefix_settings(SimpleNamespace()) == (False, 2)
    on = SimpleNamespace(radio_id_county_prefix_enabled=True, radio_id_county_prefix_digits=3)
    assert suspects.county_prefix_settings(on) == (True, 3)


# ---- over the table --------------------------------------------------------------------


def _radio(session: Session, system: System, radio_id: int, alias: str | None, **fields: object) -> Radio:
    radio = Radio(
        system_id=system.id,
        radio_id=radio_id,
        alias=alias,
        alias_source=fields.pop("alias_source", "recorder" if alias else None),
        **fields,
    )
    session.add(radio)
    session.flush()
    return radio


def _talker(session: Session, radio: Radio, value: str, sightings: int) -> None:
    session.add(
        RadioAliasCandidate(
            radio_pk=radio.id,
            source="talker",
            value=value,
            confidence="full",
            first_seen_at=NOW - timedelta(days=3),
            last_seen_at=NOW - timedelta(days=1),
            sightings=sightings,
        )
    )


def seed(session: Session) -> dict[str, int]:
    """One radio per rule on "Alpha Net", the near misses, and one radio on "Beta Net".

    ``shared_alias`` needs more than ``suspect_shared_alias_min`` radios: three
    ``CONSOLE`` radios against a threshold of 2.  Returns the radio pks by name.
    """
    alpha = System(name="Alpha Net")
    beta = System(name="Beta Net")
    session.add_all([alpha, beta])
    session.flush()
    pk: dict[str, int] = {}
    pk["head7"] = _radio(session, alpha, 1000001, "UNIT_A1", alias_confidence="unknown").id
    pk["longer"] = _radio(
        session, alpha, 1000002, "UNIT_A12", alias_confidence="full", alias_source="talker"
    ).id
    pk["head7_conf"] = _radio(
        session, alpha, 1000011, "MEDIC_9", alias_confidence="head7", alias_source="import"
    ).id
    # Seven characters but on-air (complete): never truncated, even with a longer namesake.
    pk["full7"] = _radio(
        session, alpha, 1000012, "UNIT_B1", alias_confidence="full", alias_source="talker"
    ).id
    _radio(session, alpha, 1000013, "UNIT_B12", alias_confidence="full", alias_source="talker")
    pk["corrupt_chars"] = _radio(session, alpha, 1000003, "UNIT_C?").id
    pk["numeric_only"] = _radio(session, alpha, 1000004, "4661").id
    pk["equals_radio_id"] = _radio(session, alpha, 1000005, "1000005").id
    for n in range(3):
        pk[f"shared{n}"] = _radio(session, alpha, 1000020 + n, "CONSOLE" if n else "Console").id
    pk["county_prefix_mismatch"] = _radio(session, alpha, 5712345, "52-E1").id
    pk["test_keyword"] = _radio(session, alpha, 1000006, "Test Radio").id
    conflicting = _radio(session, alpha, 1000007, None)
    pk["conflicting_talker"] = conflicting.id
    _talker(session, conflicting, "UNIT_D1", 6)
    _talker(session, conflicting, "UNIT_D2", 4)
    agreed = _radio(session, alpha, 1000008, "UNIT_E1", alias_source="talker", alias_confidence="full")
    pk["clean"] = agreed.id
    _talker(session, agreed, "UNIT_E1", 9)
    _talker(session, agreed, "UNIT_E2", 1)
    pk["beta"] = _radio(session, beta, 1000009, "UNIT_F?").id
    session.commit()
    pk["alpha_system"], pk["beta_system"] = alpha.id, beta.id
    return pk


def _rules(result: suspects.SuspectResult, pk: int) -> set[str]:
    return set(result.flags.get(pk, {}))


@requires_db
def test_one_radio_per_rule(session: Session) -> None:
    pk = seed(session)
    result = suspects.evaluate(session, knobs(radio_id_county_prefix_enabled=True), now=NOW)

    assert _rules(result, pk["head7"]) == {"head7"}
    assert "UNIT_A12" in result.flags[pk["head7"]]["head7"]
    assert _rules(result, pk["head7_conf"]) == {"head7"}
    assert _rules(result, pk["corrupt_chars"]) == {"corrupt_chars"}
    assert _rules(result, pk["numeric_only"]) == {"numeric_only"}
    assert _rules(result, pk["equals_radio_id"]) == {"equals_radio_id", "numeric_only"}
    for n in range(3):
        assert _rules(result, pk[f"shared{n}"]) == {"shared_alias"}
    assert result.flags[pk["shared0"]]["shared_alias"] == "carried by 3 radio ids"
    assert _rules(result, pk["county_prefix_mismatch"]) == {"county_prefix_mismatch"}
    assert _rules(result, pk["test_keyword"]) == {"test_keyword"}
    assert _rules(result, pk["conflicting_talker"]) == {"conflicting_talker"}
    assert "60%" in result.flags[pk["conflicting_talker"]]["conflicting_talker"]
    # the near misses
    for name in ("longer", "full7", "clean"):
        assert _rules(result, pk[name]) == set(), name
    assert _rules(result, pk["beta"]) == {"corrupt_chars"}

    counts = result.counts()
    assert counts == {
        "head7": 2,
        "corrupt_chars": 2,
        "numeric_only": 2,
        "equals_radio_id": 1,
        "shared_alias": 3,
        "county_prefix_mismatch": 1,
        "test_keyword": 1,
        "conflicting_talker": 1,
    }
    assert all(result.available.values())
    assert result.matching(["test_keyword", "equals_radio_id"]) == sorted(
        [pk["test_keyword"], pk["equals_radio_id"]]
    )


@requires_db
def test_rules_that_are_switched_off(session: Session) -> None:
    pk = seed(session)
    result = suspects.evaluate(session, knobs(suspect_test_keywords="", suspect_shared_alias_min=3), now=NOW)
    assert result.available["county_prefix_mismatch"] is False
    assert "radio_id_county_prefix_enabled" in result.notes["county_prefix_mismatch"]
    assert result.available["test_keyword"] is False
    counts = result.counts()
    assert counts["county_prefix_mismatch"] == counts["test_keyword"] == 0
    assert counts["shared_alias"] == 0  # three radios is not more than three
    assert pk["county_prefix_mismatch"] not in result.flags


@requires_db
def test_a_tie_is_a_conflict_only_with_enough_sightings(session: Session) -> None:
    system = System(name="Alpha Net")
    session.add(system)
    session.flush()
    few, many = _radio(session, system, 1, None), _radio(session, system, 2, None)
    _talker(session, few, "UNIT_A1", 1)
    _talker(session, few, "UNIT_A2", 1)
    _talker(session, many, "UNIT_B1", 3)
    _talker(session, many, "UNIT_B2", 3)
    session.commit()
    result = suspects.evaluate(session, knobs(), now=NOW)
    assert set(result.flags) == {many.id}
    assert "tie 3 of 6" in result.flags[many.id]["conflicting_talker"]


@requires_db
def test_the_system_filter(session: Session) -> None:
    pk = seed(session)
    result = suspects.evaluate(session, knobs(), system_id=pk["beta_system"], now=NOW)
    assert set(result.flags) == {pk["beta"]}
    alpha = suspects.evaluate(session, knobs(), system_id=pk["alpha_system"], now=NOW)
    assert pk["beta"] not in alpha.flags and pk["conflicting_talker"] in alpha.flags


@requires_db
def test_the_csv(session: Session) -> None:
    system = System(name="Alpha Net")
    session.add(system)
    session.flush()
    _radio(session, system, 1000001, "=UNIT?")  # off the air: must not run as a formula
    _radio(session, system, 1000002, "UNIT_A1")
    session.commit()
    result = suspects.evaluate(session, knobs(), now=NOW)
    text_ = suspects.to_csv(suspects.load_rows(session, result, result.matching()))
    lines = list(csv.reader(io.StringIO(text_)))
    assert tuple(lines[0]) == suspects.CSV_COLUMNS and len(lines) == 2
    row = dict(zip(lines[0], lines[1], strict=True))
    assert row["alias"] == "'=UNIT?" and row["rules"] == "corrupt_chars" and row["system"] == "Alpha Net"


@requires_db
def test_the_cli(session: Session) -> None:
    from app import cli

    seed(session)
    runner = CliRunner()
    out = runner.invoke(cli.app, ["radios", "suspect-aliases"])
    assert out.exit_code == 0, out.output
    assert "corrupt_chars" in out.output and "off (needs the county-prefix" in out.output
    # Default threshold is 10, so the three CONSOLE radios are not shared here.
    assert "shared_alias" in out.output
    one = runner.invoke(
        cli.app, ["radios", "suspect-aliases", "--rule", "corrupt_chars", "--system", "Beta Net"]
    )
    assert one.exit_code == 0, one.output
    assert "1 radios flagged by corrupt_chars" in one.output and "UNIT_F?" in one.output
    as_csv = runner.invoke(cli.app, ["radios", "suspect-aliases", "--csv", "--rule", "test_keyword"])
    assert as_csv.exit_code == 0
    lines = list(csv.reader(io.StringIO(as_csv.stdout)))
    assert tuple(lines[0]) == suspects.CSV_COLUMNS and len(lines) == 2 and lines[1][6] == "Test Radio"
    bad = runner.invoke(cli.app, ["radios", "suspect-aliases", "--rule", "nope"])
    assert bad.exit_code == 2 and "unknown rule" in bad.output
    missing = runner.invoke(cli.app, ["radios", "suspect-aliases", "--system", "Gamma"])
    assert missing.exit_code == 2
