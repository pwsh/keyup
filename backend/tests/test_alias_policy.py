"""The alias rule (app.services.alias.decide), as a table — no database.

Every pair of sources, the manual lock, the truncation extension, the equal-rank rules and
the normalisation.  Aliases are synthetic (``UNIT_A1`` and friends).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import product

import pytest

from app.models import ALIAS_SOURCES
from app.services.alias import ALIAS_RANK, clean, decide, is_truncated, normalise, rank

T0 = datetime(2026, 11, 1, tzinfo=UTC)
LATER = T0 + timedelta(days=1)


def run(
    current: str | None,
    current_source: str | None,
    value: str | None,
    source: str,
    *,
    confidence: str | None = "unknown",
    current_at: datetime | None = T0,
    at: datetime | None = LATER,
) -> tuple[str, str]:
    return decide(
        current=current,
        current_source=current_source,
        current_confidence=confidence,
        current_at=current_at,
        value=value,
        source=source,
        at=at,
    )


def test_every_source_has_a_rank_and_the_order_is_the_plans() -> None:
    assert set(ALIAS_RANK) == set(ALIAS_SOURCES)
    assert rank("manual") > rank("talker") > rank("import") == rank("playlist") > rank("recorder")
    # A legacy alias with no recorded source counts as the weakest claim.
    assert rank(None) == rank("recorder")


# ---- every ordered pair of sources, two unrelated values --------------------------------


@pytest.mark.parametrize(("current_source", "source"), list(product(ALIAS_SOURCES, ALIAS_SOURCES)))
def test_every_rank_pair(current_source: str, source: str) -> None:
    outcome, reason = run("UNIT_A1 OLD", current_source, "UNIT_B2 NEW", source)
    if current_source == "manual" and source != "manual":
        assert (outcome, reason) == ("kept", "manual_lock")
    elif rank(source) > rank(current_source):
        assert (outcome, reason) == ("applied", "higher_rank")
    elif rank(source) < rank(current_source):
        assert (outcome, reason) == ("candidate_only", "lower_rank")
    elif source == "manual":
        assert (outcome, reason) == ("applied", "manual")
    elif source in ("import", "playlist"):
        # Equal rank, unrelated values: the newer report wins.
        assert (outcome, reason) == ("applied", "newer")
    else:
        # talker and recorder ties are not settled here.
        assert (outcome, reason) == ("kept", "tie")


@pytest.mark.parametrize("source", ALIAS_SOURCES)
def test_an_empty_alias_takes_any_source(source: str) -> None:
    assert run(None, None, "UNIT_A1", source) == ("applied", "empty")


@pytest.mark.parametrize("source", ALIAS_SOURCES)
def test_a_legacy_alias_with_no_source_ranks_as_recorder(source: str) -> None:
    outcome, _ = run("UNIT_A1 OLD", None, "UNIT_B2 NEW", source)
    assert outcome == run("UNIT_A1 OLD", "recorder", "UNIT_B2 NEW", source)[0]


# ---- the manual lock and clearing -------------------------------------------------------


@pytest.mark.parametrize("source", [s for s in ALIAS_SOURCES if s != "manual"])
def test_manual_is_never_replaced_by_automation_even_by_an_extension(source: str) -> None:
    assert run("UNIT_A", "manual", "UNIT_A1 LONGER", source, confidence="head7") == ("kept", "manual_lock")
    assert run("UNIT_A1", "manual", "UNIT_A12345", source, confidence="full") == ("kept", "manual_lock")


def test_manual_replaces_manual() -> None:
    assert run("UNIT_A1", "manual", "UNIT_B2", "manual") == ("applied", "manual")


def test_only_manual_clears() -> None:
    assert run("UNIT_A1", "talker", None, "manual") == ("applied", "cleared")
    assert run("UNIT_A1", "manual", "  ", "manual") == ("applied", "cleared")
    for source in ALIAS_SOURCES[1:]:
        assert run("UNIT_A1", "recorder", None, source) == ("no_change", "empty")
    # Nothing to clear.
    assert run(None, None, None, "manual") == ("no_change", "empty")


# ---- truncation extension ---------------------------------------------------------------


@pytest.mark.parametrize("source", ["talker", "import", "playlist", "recorder"])
@pytest.mark.parametrize("current_source", ["talker", "import", "playlist", "recorder"])
def test_a_head7_value_is_extended_regardless_of_rank(current_source: str, source: str) -> None:
    got = run("UNIT_A1", current_source, "UNIT_A1 ENGINE", source, confidence="head7")
    assert got == ("applied", "truncation_extension")


def test_seven_characters_not_known_full_count_as_truncated() -> None:
    # Length 7 with no confidence recorded: a lower-ranked longer value still extends it.
    assert run("UNIT_A1", "talker", "UNIT_A1 ENGINE", "recorder", confidence="unknown") == (
        "applied",
        "truncation_extension",
    )
    assert run("UNIT_A1", "talker", "UNIT_A1 ENGINE", "recorder", confidence=None)[0] == "applied"
    # A full seven-character on-air alias is complete; the longer recorder name is a candidate.
    assert run("UNIT_A1", "talker", "UNIT_A1 ENGINE", "recorder", confidence="full") == (
        "candidate_only",
        "lower_rank",
    )


def test_truncation_needs_a_true_prefix() -> None:
    assert run("UNIT_A1", "talker", "UNIT_B2 ENGINE", "import", confidence="head7") == (
        "candidate_only",
        "lower_rank",
    )
    # Not longer: a different seven-character value is not an extension.
    assert run("UNIT_A1", "import", "UNIT_A2", "recorder", confidence="head7") == (
        "candidate_only",
        "lower_rank",
    )


def test_truncation_matches_case_and_spacing_insensitively() -> None:
    got = run("unit a1", "import", "UNIT  A1 ENGINE\x00\x00", "recorder", confidence="head7")
    assert got == ("applied", "truncation_extension")


# ---- equal rank -------------------------------------------------------------------------


@pytest.mark.parametrize(("current_source", "source"), [("import", "playlist"), ("talker", "talker")])
def test_equal_rank_longer_extends_shorter(current_source: str, source: str) -> None:
    assert run("UNIT_A12", current_source, "UNIT_A12 ENGINE", source) == ("applied", "extends")
    assert run("UNIT_A12 ENGINE", current_source, "UNIT_A12", source) == ("kept", "kept_longer")


def test_equal_rank_import_ties_go_to_the_newer_report() -> None:
    assert run("UNIT_A1 OLD", "import", "UNIT_B2 NEW", "playlist", current_at=T0, at=LATER) == (
        "applied",
        "newer",
    )
    assert run("UNIT_A1 OLD", "playlist", "UNIT_B2 NEW", "import", current_at=LATER, at=T0) == (
        "kept",
        "older",
    )
    # No time on the current value: the incoming one is newer.
    assert run("UNIT_A1 OLD", "import", "UNIT_B2 NEW", "import", current_at=None, at=T0)[0] == "applied"


def test_talker_ties_are_left_to_the_consensus_rule() -> None:
    assert run("UNIT_A1 OLD", "talker", "UNIT_B2 NEW", "talker") == ("kept", "tie")


# ---- the same value ---------------------------------------------------------------------


def test_the_same_value_is_no_change_unless_a_stronger_source_confirms_it() -> None:
    assert run("UNIT_A1", "import", "unit_a1 ", "import") == ("no_change", "same_value")
    assert run("UNIT_A1", "talker", "UNIT_A1", "import") == ("no_change", "same_value")
    assert run("UNIT_A1", "import", "UNIT_A1", "talker") == ("applied", "stronger_source")
    assert run("UNIT_A1", "import", "UNIT_A1", "manual") == ("applied", "stronger_source")
    assert run("UNIT_A1", "manual", "UNIT_A1", "manual") == ("no_change", "same_value")
    # An operator re-casing their own entry is applied.
    assert run("UNIT_A1", "manual", "Unit_A1", "manual") == ("applied", "stronger_source")


# ---- normalisation ----------------------------------------------------------------------


def test_normalisation() -> None:
    assert clean("  UNIT_A1\x00\x00 ") == "UNIT_A1"
    assert clean("\x00 ") is None
    assert clean(None) is None
    assert normalise(" Unit   A1\x00") == "unit a1"
    assert normalise(None) == ""


def test_is_truncated() -> None:
    assert is_truncated("UNIT_A1", "unknown")
    assert is_truncated("UNIT_A1", None)
    assert not is_truncated("UNIT_A1", "full")
    assert is_truncated("UNIT", "head7")
    assert not is_truncated("UNIT_A12", "unknown")
    assert not is_truncated(None, "head7")
