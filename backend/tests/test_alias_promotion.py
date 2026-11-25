"""P2: on-air talker aliases promoted to the radio's alias (app.services.alias_promotion).

* the consensus rule and the quality predicates, as tables (no database);
* the fold and the promotion over real ``calls`` rows: consensus promotes, a 50/50 split does
  not, a ``head7`` import is extended, a manual alias is kept, numeric-only and corrupt
  values are stored but never promoted, a shorter prefix of the current talker alias is a
  candidate only, a reprogrammed radio follows the new consensus, duplicates count once;
* the worker's watermark: initialised without counting history, advanced, idempotent;
* the backfill: windows, the watermark split with the worker, the overlap guard, dry run, CLI;
* the scheduler registers the job.

Aliases are synthetic (``UNIT_A1`` and friends).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import count
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app.models import ActivityEvent, Call, Radio, RadioAliasCandidate, Setting, System
from app.services import alias_promotion as promotion
from app.services.alias_promotion import SETTLE, consensus
from app.services.alias_quality import (
    has_corrupt_chars,
    ineligible_reason,
    is_eligible,
    is_head7,
    is_numeric_only,
)
from tests.conftest import requires_db

NOW = datetime.now(UTC).replace(microsecond=0)
DAY = timedelta(days=1)
_files = count()


def knobs(**overrides: object) -> SimpleNamespace:
    values = {
        "alias_promote_enabled": True,
        "alias_promote_window_days": 90,
        "alias_promote_min_sightings": 3,
        "alias_promote_min_share": 0.8,
    }
    return SimpleNamespace(**(values | overrides))


# ---- the rule, no database -----------------------------------------------------------


def verdict(*rows: tuple[str, int]) -> promotion.Verdict:
    return consensus(((v, n, NOW) for v, n in rows), min_sightings=3, min_share=0.8)


def test_a_clear_majority_is_promoted() -> None:
    result = verdict(("UNIT_A1", 8), ("UNIT_B2", 2))
    assert (result.value, result.reason, result.top, result.total) == ("UNIT_A1", "consensus", 8, 10)


def test_exactly_the_share_is_enough() -> None:
    assert verdict(("UNIT_A1", 4), ("UNIT_B2", 1)).value == "UNIT_A1"


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ((("UNIT_A1", 3), ("UNIT_B2", 3)), "tie"),
        ((("UNIT_A1", 7), ("UNIT_B2", 3)), "conflicting"),
        ((("UNIT_A1", 2),), "too_few"),
        ((("466", 9), ("UNIT_A?", 9)), "no_eligible"),
        ((), "no_eligible"),
    ],
)
def test_no_consensus(rows: tuple[tuple[str, int], ...], reason: str) -> None:
    result = verdict(*rows)
    assert (result.value, result.reason) == (None, reason)


def test_ineligible_values_neither_win_nor_dilute() -> None:
    assert verdict(("466", 50), ("UNIT_A1", 3)).value == "UNIT_A1"


def test_spellings_that_normalise_alike_are_one_value_spelled_as_seen_most() -> None:
    result = verdict(("unit a1", 1), ("UNIT  A1", 2), ("UNIT A1", 3))
    assert (result.value, result.top) == ("UNIT A1", 6)


def test_the_quality_predicates() -> None:
    assert is_numeric_only("466") and is_numeric_only("57-213") and is_numeric_only(" 12 ")
    assert not is_numeric_only("57-213C") and not is_numeric_only(None)
    assert has_corrupt_chars("HPD-870?") and has_corrupt_chars("WC~1") and has_corrupt_chars("A*")
    assert not has_corrupt_chars("UNIT_A1")
    assert ineligible_reason("\x00 ") == "empty"
    assert ineligible_reason("466") == "numeric_only"
    assert ineligible_reason("UNIT?1") == "corrupt_chars"
    assert is_eligible("UNIT_A1") and is_eligible("07_Cons")
    assert is_head7("UNIT_A1") and not is_head7("UNIT_A1", "full") and is_head7("UNIT", "head7")


def test_the_alias_module_still_exports_its_helpers() -> None:
    from app.services import alias, alias_quality

    assert alias.clean is alias_quality.clean
    assert alias.normalise is alias_quality.normalise
    assert alias.is_truncated is alias_quality.is_truncated
    assert alias.HEAD7 == 7


# ---- fixtures ------------------------------------------------------------------------


def make_system(session) -> System:  # noqa: ANN001
    system = System(name="Alias Test")
    session.add(system)
    session.flush()
    return system


def make_radio(session, system: System, radio_id: int = 1001, **alias: object) -> Radio:  # noqa: ANN001
    radio = Radio(system_id=system.id, radio_id=radio_id, **alias)
    session.add(radio)
    session.flush()
    return radio


def add_calls(  # noqa: PLR0913
    session,  # noqa: ANN001
    radio: Radio,
    alias: str | None,
    n: int,
    *,
    started: datetime | None = None,
    ingested: datetime | None = None,
    duplicate_of: int | None = None,
) -> list[int]:
    started = started or NOW - DAY
    ids = []
    for i in range(n):
        at = started + timedelta(seconds=10 * i)
        call = Call(
            system_id=radio.system_id,
            radio_id=radio.id,
            talker_alias=alias,
            recorded_at=at + timedelta(seconds=3),
            started_at=at,
            started_local=at.replace(tzinfo=None),
            ended_at=at + timedelta(seconds=3),
            duration_s=Decimal("3.000"),
            file_path=f"alias/{next(_files)}.mp3",
            file_name="call.mp3",
            duplicate_of=duplicate_of,
        )
        # Ingested as it was heard, unless the test says otherwise (a backlog upload).
        call.ingested_at = ingested or at
        session.add(call)
        session.flush()
        ids.append(call.id)
    return ids


def candidates(session, radio: Radio) -> dict[str, int]:  # noqa: ANN001
    rows = session.execute(
        select(RadioAliasCandidate.value, RadioAliasCandidate.sightings).where(
            RadioAliasCandidate.radio_pk == radio.id, RadioAliasCandidate.source == "talker"
        )
    )
    return dict(rows.all())


def backfill(session, **kwargs: object) -> promotion.Report:  # noqa: ANN001
    session.commit()
    options = {"since": NOW - 30 * DAY, "until": NOW, "step": 7 * DAY, "now": NOW} | kwargs
    settings = options.pop("settings", knobs())
    return promotion.backfill(session, settings, **options)


def reload(session, radio: Radio) -> Radio:  # noqa: ANN001
    session.expire_all()
    return session.get(Radio, radio.id)


# ---- fold and promote ----------------------------------------------------------------


@requires_db
def test_the_consensus_becomes_the_radio_alias(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 4)
    add_calls(session, radio, "UNIT_B2", 1)
    report = backfill(session)
    radio = reload(session, radio)
    assert (radio.alias, radio.alias_source, radio.alias_confidence) == ("UNIT_A1", "talker", "full")
    assert candidates(session, radio) == {"UNIT_A1": 4, "UNIT_B2": 1}
    assert report.outcomes == {"applied:empty": 1}
    assert report.calls == 5 and report.pairs == 2 and len(report.radios) == 1
    # Audited like every applied change.
    events = session.scalars(select(ActivityEvent).where(ActivityEvent.kind == "radio.alias_changed")).all()
    assert [e.meta["source"] for e in events] == ["talker"]


@requires_db
def test_a_fifty_fifty_split_promotes_nothing(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 3)
    add_calls(session, radio, "UNIT_B2", 3)
    report = backfill(session)
    assert reload(session, radio).alias is None
    assert candidates(session, radio) == {"UNIT_A1": 3, "UNIT_B2": 3}
    assert report.verdicts == {"tie": 1} and not report.outcomes


@pytest.mark.parametrize("value", ["82_SCSO_", "UNIT-", "A.", "UNIT /"])
def test_a_value_ending_in_a_separator_looks_cut_off(value: str) -> None:
    assert promotion.looks_cut_off(value)


@pytest.mark.parametrize("value", ["UNIT_A1", "82_SCSO_1", "JC_CAR32", "CAMBUS_BASE1"])
def test_a_whole_name_does_not_look_cut_off(value: str) -> None:
    assert not promotion.looks_cut_off(value)


@requires_db
def test_a_cut_off_value_is_not_promoted(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "82_SCSO_", 5)
    report = backfill(session)
    assert reload(session, radio).alias is None
    assert report.verdicts == {"cut_off": 1} and not report.outcomes


@requires_db
def test_an_eight_character_prefix_of_a_longer_on_air_name_is_cut_off(session) -> None:  # noqa: ANN001
    system = make_system(session)
    cut = make_radio(session, system, 1001)
    whole = make_radio(session, system, 1002)
    add_calls(session, cut, "92_Conso", 5)
    add_calls(session, whole, "92_Console1", 5)
    report = backfill(session)
    assert reload(session, cut).alias is None
    assert reload(session, whole).alias == "92_Console1"
    assert report.verdicts == {"cut_off": 1, "consensus": 1}


@requires_db
def test_a_value_another_radio_sends_is_shared_and_not_promoted(session) -> None:  # noqa: ANN001
    system = make_system(session)
    first = make_radio(session, system, 1001)
    second = make_radio(session, system, 1002)
    add_calls(session, first, "DISPATCH1", 4)
    add_calls(session, second, "dispatch1", 3)
    report = backfill(session)
    assert reload(session, first).alias is None and reload(session, second).alias is None
    assert report.verdicts == {"shared": 2} and not report.outcomes


@requires_db
def test_a_value_another_radio_already_carries_is_shared(session) -> None:  # noqa: ANN001
    system = make_system(session)
    make_radio(session, system, 1002, alias="ENGINE12", alias_source="import", alias_confidence="full")
    radio = make_radio(session, system, 1001)
    add_calls(session, radio, "ENGINE12", 4)
    report = backfill(session)
    assert reload(session, radio).alias is None
    assert report.verdicts == {"shared": 1}


@requires_db
def test_a_stray_sighting_on_another_radio_does_not_make_a_value_shared(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system, 1001)
    other = make_radio(session, system, 1002)
    add_calls(session, radio, "UNIT_A1", 4)
    add_calls(session, other, "UNIT_A1", 2)  # below alias_promote_min_sightings
    backfill(session)
    assert reload(session, radio).alias == "UNIT_A1"


@requires_db
def test_one_unit_in_several_address_forms_is_not_shared(session) -> None:  # noqa: ANN001
    system = make_system(session)
    plain = make_radio(session, system, 1001)
    qualified = make_radio(session, system, 1001, wacn=0xBEE00, home_system_id=57)
    add_calls(session, plain, "UNIT_A1", 4)
    add_calls(session, qualified, "UNIT_A1", 4)
    report = backfill(session)
    assert reload(session, plain).alias == "UNIT_A1"
    assert reload(session, qualified).alias == "UNIT_A1"
    assert report.verdicts == {"consensus": 2}


@requires_db
def test_a_head7_import_is_extended_by_the_talker_alias(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system, alias="ENGINE1", alias_source="import", alias_confidence="head7")
    add_calls(session, radio, "ENGINE12", 3)
    backfill(session)
    radio = reload(session, radio)
    assert (radio.alias, radio.alias_source) == ("ENGINE12", "talker")


@requires_db
def test_a_manual_alias_is_kept(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system, alias="MY NAME", alias_source="manual", alias_confidence="full")
    add_calls(session, radio, "UNIT_A1", 6)
    report = backfill(session)
    radio = reload(session, radio)
    assert (radio.alias, radio.alias_source) == ("MY NAME", "manual")
    assert candidates(session, radio) == {"UNIT_A1": 6}
    assert report.outcomes == {"kept:manual_lock": 1}


@requires_db
@pytest.mark.parametrize("value", ["466", "UNIT?A1", "WC~AMB"])
def test_numeric_and_corrupt_values_are_stored_never_promoted(session, value: str) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, value, 5)
    add_calls(session, radio, "   ", 2)  # empty once cleaned: not stored at all
    report = backfill(session)
    assert reload(session, radio).alias is None
    assert candidates(session, radio) == {value: 5}
    assert report.ineligible_pairs == 1 and report.verdicts == {"no_eligible": 1}


@requires_db
def test_a_shorter_prefix_of_the_talker_alias_is_a_candidate_only(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system, alias="UNIT_A12", alias_source="talker", alias_confidence="full")
    add_calls(session, radio, "UNIT_A1", 4)
    report = backfill(session)
    assert reload(session, radio).alias == "UNIT_A12"
    assert report.outcomes == {"kept:kept_longer": 1}


@requires_db
def test_a_reprogrammed_radio_follows_the_new_consensus(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system, alias="OLD_NAME", alias_source="talker", alias_confidence="full")
    add_calls(session, radio, "NEW_NAME", 5)
    report = backfill(session)
    assert reload(session, radio).alias == "NEW_NAME"
    assert report.outcomes == {"applied:consensus": 1}


@requires_db
def test_sightings_outside_the_window_do_not_vote(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 5, started=NOW - 20 * DAY)
    backfill(session, settings=knobs(alias_promote_window_days=10))
    assert reload(session, radio).alias is None
    assert candidates(session, radio) == {"UNIT_A1": 5}


@requires_db
def test_a_reconciled_duplicate_counts_once(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    primary = add_calls(session, radio, "UNIT_A1", 2)
    add_calls(session, radio, "UNIT_A1", 1, duplicate_of=primary[0])
    report = backfill(session)
    assert candidates(session, radio) == {"UNIT_A1": 2}
    assert report.verdicts == {"too_few": 1}


# ---- the worker pass: watermark ------------------------------------------------------


@requires_db
def test_the_first_worker_pass_sets_the_watermark_and_counts_no_history(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 5, ingested=NOW - DAY)
    session.commit()
    report = promotion.run_incremental(session, knobs(), now=NOW)
    assert report.skipped == "initialised"
    assert promotion.read_watermark(session) == NOW - SETTLE
    assert candidates(session, radio) == {}


@requires_db
def test_the_watermark_advances_and_a_rerun_counts_nothing_twice(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    promotion.set_watermark(session, NOW - DAY)
    add_calls(session, radio, "UNIT_A1", 2, ingested=NOW - 2 * DAY)  # before the mark: history
    add_calls(session, radio, "UNIT_A1", 3, ingested=NOW - 2 * SETTLE)
    add_calls(session, radio, "UNIT_A1", 4, ingested=NOW - timedelta(minutes=1))  # still settling
    session.commit()

    first = promotion.run_incremental(session, knobs(), now=NOW)
    assert (first.calls, first.promoted) == (3, 1)
    assert promotion.read_watermark(session) == NOW - SETTLE
    assert candidates(session, radio) == {"UNIT_A1": 3}
    assert reload(session, radio).alias == "UNIT_A1"

    again = promotion.run_incremental(session, knobs(), now=NOW)
    assert again.skipped == "up_to_date" and candidates(session, radio) == {"UNIT_A1": 3}

    # Ten minutes on, the settling calls are in; the promoted alias is no change.
    later = promotion.run_incremental(session, knobs(), now=NOW + timedelta(minutes=10))
    assert later.calls == 4 and later.outcomes == {"no_change:same_value": 1}
    assert candidates(session, radio) == {"UNIT_A1": 7}
    assert promotion.read_watermark(session) == NOW + timedelta(minutes=10) - SETTLE
    events = session.scalars(select(ActivityEvent).where(ActivityEvent.kind == "radio.alias_changed")).all()
    assert len(events) == 1


@requires_db
def test_a_long_outage_is_caught_up_a_day_at_a_time(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    promotion.set_watermark(session, NOW - 3 * DAY)
    add_calls(session, radio, "UNIT_A1", 1, ingested=NOW - 2 * DAY - timedelta(hours=1))
    add_calls(session, radio, "UNIT_A1", 1, ingested=NOW - DAY)
    session.commit()
    first = promotion.run_incremental(session, knobs(), now=NOW)
    assert first.calls == 1 and promotion.read_watermark(session) == NOW - 2 * DAY
    second = promotion.run_incremental(session, knobs(), now=NOW)
    assert second.calls == 1 and promotion.read_watermark(session) == NOW - DAY


@requires_db
def test_switched_off_the_pass_does_nothing(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    promotion.set_watermark(session, NOW - DAY)
    add_calls(session, radio, "UNIT_A1", 5, ingested=NOW - 2 * SETTLE)
    session.commit()
    report = promotion.run_incremental(session, knobs(alias_promote_enabled=False), now=NOW)
    assert report.skipped == "disabled"
    assert promotion.read_watermark(session) == NOW - DAY
    assert candidates(session, radio) == {}


# ---- the backfill --------------------------------------------------------------------


@requires_db
def test_the_backfill_and_the_worker_split_the_calls_at_the_watermark(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 3, started=NOW - 10 * DAY, ingested=NOW - 10 * DAY)
    # A backlog upload: old traffic, ingested after the worker's mark — the worker's to count.
    add_calls(session, radio, "UNIT_A1", 2, started=NOW - 9 * DAY, ingested=NOW - 2 * SETTLE)
    session.commit()
    promotion.set_watermark(session, NOW - DAY)
    report = backfill(session, since=NOW - 20 * DAY, step=3 * DAY)
    assert report.windows == 7 and report.calls == 3
    assert promotion.read_watermark(session) == NOW - DAY
    worker = promotion.run_incremental(session, knobs(), now=NOW)
    assert worker.calls == 2
    assert candidates(session, radio) == {"UNIT_A1": 5}


@requires_db
def test_the_backfill_sets_a_missing_watermark_and_refuses_to_count_twice(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 3)
    backfill(session)
    assert promotion.read_watermark(session) == NOW - SETTLE
    assert promotion.backfilled_ranges(session) == [(NOW - 30 * DAY, NOW)]
    with pytest.raises(ValueError, match="already backfilled"):
        backfill(session, since=NOW - 5 * DAY)
    assert candidates(session, radio) == {"UNIT_A1": 3}
    # A range that does not overlap is fine.
    backfill(session, since=NOW - 60 * DAY, until=NOW - 30 * DAY)
    forced = backfill(session, force=True)
    assert forced.calls == 3 and candidates(session, radio) == {"UNIT_A1": 6}


@requires_db
def test_a_dry_run_writes_nothing(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 4)
    report = backfill(session, dry_run=True)
    assert report.promoted == 1 and report.dry_run
    assert reload(session, radio).alias is None
    assert candidates(session, radio) == {}
    assert session.get(Setting, promotion.WATERMARK_KEY) is None
    assert session.get(Setting, promotion.BACKFILL_KEY) is None


@requires_db
def test_a_dry_run_previews_verdicts_while_promotion_is_off(session) -> None:  # noqa: ANN001
    # The dry run is how the owner decides whether to turn promotion on, so it must show
    # what would happen even while alias_promote_enabled is off.
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 4)
    report = backfill(session, dry_run=True, settings=knobs(alias_promote_enabled=False))
    assert report.skipped is None
    assert report.promoted == 1 and report.dry_run
    assert reload(session, radio).alias is None
    assert candidates(session, radio) == {}


@requires_db
def test_a_real_backfill_folds_but_does_not_promote_while_promotion_is_off(session) -> None:  # noqa: ANN001
    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 4)
    report = backfill(session, settings=knobs(alias_promote_enabled=False))
    assert report.skipped == "promotion_disabled" and report.promoted == 0
    assert reload(session, radio).alias is None
    assert candidates(session, radio) == {"UNIT_A1": 4}


@requires_db
def test_the_cli_reports_and_promotes(session) -> None:  # noqa: ANN001
    from app import cli

    system = make_system(session)
    radio = make_radio(session, system)
    add_calls(session, radio, "UNIT_A1", 4)
    session.commit()
    since = (NOW - 7 * DAY).date().isoformat()
    dry = CliRunner().invoke(cli.app, ["radios", "promote-aliases", "--since", since, "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert reload(session, radio).alias is None
    applied = CliRunner().invoke(cli.app, ["radios", "promote-aliases", "--since", since, "--step-days", "2"])
    assert applied.exit_code == 0, applied.output
    body = json.loads(applied.stdout[applied.stdout.index("{") :])
    assert (body["calls"], body["promoted"], body["windows"]) == (4, 1, 4)
    assert reload(session, radio).alias == "UNIT_A1"
    again = CliRunner().invoke(cli.app, ["radios", "promote-aliases", "--since", since])
    assert again.exit_code == 2 and "already backfilled" in again.output


# ---- scheduling ----------------------------------------------------------------------


@requires_db
def test_the_worker_schedules_the_pass_every_fifteen_minutes(session, settings, monkeypatch) -> None:  # noqa: ANN001
    from apscheduler.schedulers.background import BackgroundScheduler

    from app.worker import ALIAS_PROMOTION_MINUTES, Worker

    monkeypatch.setattr(BackgroundScheduler, "start", lambda self, *a, **k: None)
    worker = Worker(settings)
    worker.start_scheduler()
    job = worker.scheduler.get_job("alias_promotion")
    assert job is not None and ALIAS_PROMOTION_MINUTES == 15
    assert job.trigger.interval == timedelta(minutes=15)
    assert job.func == worker.run_alias_promotion
    # One pass against the real database: the first one sets the watermark.
    worker.run_alias_promotion()
    session.expire_all()
    assert promotion.read_watermark(session) is not None
