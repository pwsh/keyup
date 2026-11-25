"""P4: agency / kind / home-system suggestions (app.services.radio_inference).

* the rule evaluation as a table, no database: longest prefix, system rule over global,
  equal rules that disagree, gaps only, rejected values, the county-prefix convention;
* :func:`run` writes only the suggestion columns (never ``agency_code`` / ``kind`` /
  ``home_system_id``), is idempotent, and clears a suggestion once its gap is filled;
* accept writes the real column and clears the suggestion; reject remembers it, and the
  next run does not suggest it again; a home system that would collide is skipped;
* the import hooks: the dry-run preview and the post-commit refresh;
* the CLI.

Every prefix, agency and alias here is synthetic.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from app.models import ActivityEvent, Agency, AliasPrefixRule, Radio, Setting, System
from app.services import radio_inference as inference
from app.services.radio_inference import COUNTY_RULE, Config, Facts, Rule
from tests.conftest import requires_db

NOW = datetime(2026, 11, 11, 4, 40, tzinfo=UTC)
OFF = SimpleNamespace()
ON = SimpleNamespace(radio_id_county_prefix_enabled=True, radio_id_county_prefix_digits=2)


def facts(alias: str | None, **fields: object) -> Facts:
    base: dict[str, object] = {
        "pk": 1,
        "system_id": 1,
        "radio_id": 1000001,
        "wacn": 0,
        "home_system_id": 0,
        "alias": alias,
        "alias_source": "talker",
        "alias_confidence": "full",
        "agency_code": None,
        "kind": "unknown",
    }
    return Facts(**(base | fields))  # type: ignore[arg-type]


RULES = [
    Rule(1, None, "ZZ-", "AGY_A", None),
    Rule(2, None, "ZZ-E", "AGY_B", "mobile"),
    Rule(3, 1, "ZZ-E", "AGY_C", None),  # system 1's own rule, same length as rule 2
    Rule(4, None, "QQ", "AGY_D", None),
    Rule(5, None, "qq", "AGY_E", None),  # same length as 4, disagrees
    Rule(6, None, "KK ", None, "console"),
]


def values(found: dict[str, inference.Suggestion]) -> dict[str, object]:
    return {name: (s.value, s.rule_id) for name, s in found.items()}


# ---- evaluation, no database -----------------------------------------------------------


@pytest.mark.parametrize(
    ("alias", "fields", "expected"),
    [
        # the longest prefix wins; rule 2 also suggests a kind
        ("ZZ-X1", {}, {"agency": ("AGY_A", 1)}),
        ("zz-e1", {"system_id": 2}, {"agency": ("AGY_B", 2), "kind": ("mobile", 2)}),
        # a system's own rule beats a global one of the same length (kind still from rule 2)
        ("ZZ-E1", {}, {"agency": ("AGY_C", 3), "kind": ("mobile", 2)}),
        # whitespace collapsed and case ignored on both sides
        ("  zz-e 1 ", {"system_id": 2}, {"agency": ("AGY_B", 2), "kind": ("mobile", 2)}),
        # two equally specific rules that disagree decide nothing
        ("QQ7", {}, {}),
        ("KK 9", {}, {"kind": ("console", 6)}),
        # gaps only: an agency already set, a kind already known
        ("ZZ-E1", {"agency_code": "OWN", "system_id": 2}, {"kind": ("mobile", 2)}),
        ("ZZ-E1", {"kind": "portable", "system_id": 2}, {"agency": ("AGY_B", 2)}),
        ("NOPE", {}, {}),
        (None, {}, {}),
    ],
)
def test_prefix_rules(alias: str | None, fields: dict, expected: dict) -> None:
    assert values(inference.suggest(facts(alias, **fields), RULES, Config())) == expected


def test_confidence_follows_the_alias_source() -> None:
    strong = inference.suggest(facts("ZZ-X1", alias_source="manual"), RULES, Config())
    weak = inference.suggest(facts("ZZ-X1", alias_source="import"), RULES, Config())
    assert strong["agency"].confidence == "high"
    assert weak["agency"].confidence == "medium"
    assert "starts with 'ZZ-'" in weak["agency"].evidence


def test_a_rejected_value_is_not_suggested_again() -> None:
    meta = {"rejected": [{"field": "agency", "value": "AGY_A", "rule_id": 1}]}
    assert inference.suggest(facts("ZZ-X1", meta=meta), RULES, Config()) == {}
    # rejecting the agency does not reject another field
    meta = {"rejected": [{"field": "agency", "value": "AGY_B", "rule_id": 2}]}
    found = inference.suggest(facts("ZZ-E1", system_id=2, meta=meta), RULES, Config())
    assert values(found) == {"kind": ("mobile", 2)}


@pytest.mark.parametrize(
    ("radio_id", "fields", "digits", "expected"),
    [
        (5212345, {}, 2, (52, "medium")),
        (5212345, {}, 3, (521, "medium")),
        (5212345, {"alias": "57-E1"}, 2, (52, "low")),  # the alias names another county
        (5212345, {"alias": "52-E1"}, 2, (52, "medium")),
        (521234, {}, 2, None),  # six digits: not the convention
        (52123456, {}, 2, None),
        (5212345, {"home_system_id": 57}, 2, None),  # already filed with one
        (512345, {}, 2, None),
        (1012345, {}, 1, (1, "medium")),
        (5212345, {}, 7, None),
    ],
)
def test_county_prefix(radio_id: int, fields: dict, digits: int, expected: tuple | None) -> None:
    alias = fields.pop("alias", None)
    found = inference.suggest(facts(alias, radio_id=radio_id, **fields), [], Config(True, digits))
    got = found.get("home_system")
    assert (None if got is None else (got.value, got.confidence)) == expected
    if got is not None:
        assert got.rule_id == COUNTY_RULE


def test_the_county_rule_is_off_by_default() -> None:
    assert Config.from_settings(OFF) == Config(False, 2)
    assert inference.suggest(facts(None, radio_id=5212345), [], Config.from_settings(OFF)) == {}


def test_the_settings_exist_and_default_off() -> None:
    from app.config import Settings
    from app.runtime_settings import SETTABLE_KEYS

    defaults = Settings()
    assert defaults.radio_id_county_prefix_enabled is False
    assert defaults.radio_id_county_prefix_digits == 2
    assert {"radio_id_county_prefix_enabled", "radio_id_county_prefix_digits"} <= SETTABLE_KEYS


# ---- over the table --------------------------------------------------------------------


def _seed(session: Session) -> dict[str, int]:
    alpha = System(name="Alpha Net")
    session.add(alpha)
    session.add_all(
        [
            Agency(code="AGY_A", name="AGENCY A", short_name="A", kind="fire"),
            Agency(code="AGY_B", name="AGENCY B", short_name="B", kind="ems"),
        ]
    )
    session.flush()
    session.add_all(
        [
            AliasPrefixRule(prefix="ZZ-", agency_code="AGY_A"),
            AliasPrefixRule(system_id=alpha.id, prefix="ZZ-M", agency_code="AGY_B", kind="mobile"),
        ]
    )
    rows = {
        "plain": Radio(system_id=alpha.id, radio_id=5212345, alias="ZZ-E1", alias_source="talker"),
        "medic": Radio(system_id=alpha.id, radio_id=5212346, alias="ZZ-M7", alias_source="import"),
        "owned": Radio(
            system_id=alpha.id, radio_id=5212347, alias="ZZ-E2", agency_code="AGY_B", kind="portable"
        ),
        # six digits: outside the county convention
        "none": Radio(system_id=alpha.id, radio_id=100001, alias="OTHER"),
    }
    session.add_all(rows.values())
    session.commit()
    ids = {name: radio.id for name, radio in rows.items()}
    ids["system"] = alpha.id
    return ids


def _get(session: Session, pk: int) -> Radio:
    session.expire_all()
    radio = session.get(Radio, pk)
    assert radio is not None
    return radio


@requires_db
def test_run_writes_only_the_suggestion_columns(session: Session) -> None:
    ids = _seed(session)
    result = inference.run(session, ON, now=NOW)
    session.commit()
    assert result.radios == 4
    plain, medic, owned, none = (_get(session, ids[n]) for n in ("plain", "medic", "owned", "none"))
    assert (plain.agency_suggested, plain.kind_suggested, plain.home_system_suggested) == ("AGY_A", None, 52)
    assert (medic.agency_suggested, medic.kind_suggested) == ("AGY_B", "mobile")
    assert medic.suggestion_meta["agency"]["confidence"] == "medium"
    assert medic.suggestion_meta["kind"]["rule_id"] == medic.suggestion_meta["agency"]["rule_id"]
    assert plain.suggestion_meta["home_system"]["rule_id"] == COUNTY_RULE
    # the real columns are untouched
    for radio in (plain, medic, none):
        assert (radio.agency_code, radio.kind, radio.home_system_id) == (None, "unknown", 0)
    # the owned radio's agency and kind are set: only its home system is a gap
    assert (owned.agency_suggested, owned.kind_suggested, owned.home_system_suggested) == (None, None, 52)
    assert none.agency_suggested is None and none.suggestion_meta is None
    # idempotent: nothing changes on a second run
    again = inference.run(session, ON, now=NOW.replace(hour=5))
    assert again.changed == 0
    assert _get(session, ids["plain"]).suggestion_meta["agency"]["at"] == NOW.isoformat()


@requires_db
def test_dry_run_writes_nothing(session: Session) -> None:
    ids = _seed(session)
    result = inference.run(session, ON, dry_run=True)
    session.commit()
    assert result.changed == 3
    assert _get(session, ids["plain"]).agency_suggested is None


@requires_db
def test_a_filled_gap_clears_the_suggestion(session: Session) -> None:
    ids = _seed(session)
    inference.run(session, OFF)
    session.commit()
    radio = _get(session, ids["plain"])
    assert radio.agency_suggested == "AGY_A"
    radio.agency_code = "AGY_B"  # an operator sets it by hand
    session.commit()
    result = inference.run(session, OFF, nightly=True)
    session.commit()
    assert result.changed == 1
    radio = _get(session, ids["plain"])
    assert radio.agency_suggested is None and radio.suggestion_meta is None


@requires_db
def test_accept_writes_the_column_and_clears_the_suggestion(session: Session) -> None:
    ids = _seed(session)
    inference.run(session, ON)
    session.commit()
    result = inference.accept(session, ids=[ids["medic"]], fields=["agency"], by="tests")
    session.commit()
    assert result.as_dict()["by_field"] == {"agency": 1, "kind": 0, "home_system": 0}
    medic = _get(session, ids["medic"])
    assert (medic.agency_code, medic.agency_suggested) == ("AGY_B", None)
    assert medic.kind == "unknown" and medic.kind_suggested == "mobile"  # not accepted
    assert "agency" not in medic.suggestion_meta and "kind" in medic.suggestion_meta
    event = session.scalars(select(ActivityEvent).where(ActivityEvent.kind == "radio.suggestions_accepted")).one()
    assert event.meta["by"] == "tests" and event.meta["ids"] == [ids["medic"]]


@requires_db
def test_accept_by_rule_takes_every_radio_citing_it(session: Session) -> None:
    ids = _seed(session)
    inference.run(session, ON)
    session.commit()
    result = inference.accept(session, rule_id=COUNTY_RULE, by="tests")
    session.commit()
    assert result.radios == 3  # plain, medic, owned: every 7-digit 52xxxxx radio
    for name in ("plain", "medic", "owned"):
        radio = _get(session, ids[name])
        assert (radio.home_system_id, radio.home_system_suggested) == (52, None)
        assert radio.agency_code in (None, "AGY_B")  # a rule_id selects that rule's fields only
    assert _get(session, ids["plain"]).agency_suggested == "AGY_A"


@requires_db
def test_a_colliding_home_system_is_skipped(session: Session) -> None:
    ids = _seed(session)
    clash = Radio(system_id=ids["system"], radio_id=5212345, home_system_id=52)
    session.add(clash)
    session.commit()
    inference.run(session, ON)
    session.commit()
    result = inference.accept(session, ids=[ids["plain"]], fields=["home_system"], by="tests")
    session.commit()
    assert result.radios == 0
    assert result.skipped[0]["id"] == ids["plain"] and str(clash.id) in result.skipped[0]["reason"]
    plain = _get(session, ids["plain"])
    assert (plain.home_system_id, plain.home_system_suggested) == (0, 52)


@requires_db
def test_reject_is_remembered(session: Session) -> None:
    ids = _seed(session)
    inference.run(session, OFF)
    session.commit()
    result = inference.reject(session, ids=[ids["plain"]], by="tests", now=NOW)
    session.commit()
    assert result.by_field["agency"] == 1
    plain = _get(session, ids["plain"])
    assert plain.agency_suggested is None and plain.agency_code is None
    assert plain.suggestion_meta == {
        "rejected": [{"field": "agency", "value": "AGY_A", "rule_id": 1, "at": NOW.isoformat(), "by": "tests"}]
    }
    # the next run does not bring it back
    inference.run(session, OFF)
    session.commit()
    assert _get(session, ids["plain"]).agency_suggested is None


def test_ids_or_rule_id_not_both() -> None:
    with pytest.raises(ValueError):
        inference.accept(None, ids=[1], rule_id=1, by="tests")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        inference.reject(None, by="tests")  # type: ignore[arg-type]


@requires_db
def test_rule_counts(session: Session) -> None:
    ids = _seed(session)
    inference.run(session, ON)
    session.commit()
    rules = {rule.prefix: rule.id for rule in session.scalars(select(AliasPrefixRule))}
    counts = inference.rule_counts(session)
    # ZZ- matches all three ZZ- aliases; it decides the agency of one (ZZ-M wins the medic,
    # the owned radio has an agency already)
    assert counts[rules["ZZ-"]] == {"matching": 3, "suggested": 1}
    assert counts[rules["ZZ-M"]] == {"matching": 1, "suggested": 1}
    assert counts[COUNTY_RULE]["suggested"] == 3
    assert ids  # seeded


# ---- import hooks ----------------------------------------------------------------------


def _county_on(session: Session) -> None:
    from app import runtime_settings

    session.add(Setting(key="radio_id_county_prefix_enabled", value=True))
    session.commit()
    runtime_settings.invalidate()


@requires_db
def test_the_import_preview_and_quarantine(session: Session) -> None:
    from zoneinfo import ZoneInfo

    from app.ingest import radio_alias_import as imp

    ids = _seed(session)
    _county_on(session)
    data = "radio_id,alias\n100001,ZZ-M9\n5212345,57-E1\n9999999,ZZ-E5\n"
    fmt, records = imp.read_records(data.encode(), tz=ZoneInfo("UTC"))
    plan = imp.plan(session, records, source_format=fmt, system_map={"*": "Alpha Net"})
    report = imp.build_report(session, plan)
    preview = report["inference_preview"]
    assert preview["available"] is True
    assert preview["radios"] == 2  # the not-heard id is not a radio
    # radio 100001 would hold ZZ-M9 after the commit: AGY_B + mobile.  5212345 keeps its
    # on-air ZZ-E1 (an import does not outrank it): AGY_A, and home system 52.
    items = {(i["field"], i["value"]): i["radios"] for i in preview["items"]}
    assert items == {("agency", "AGY_A"): 1, ("agency", "AGY_B"): 1, ("kind", "mobile"): 1, ("home_system", 52): 1}
    assert preview["would_suggest"] == {"agency": 2, "kind": 1, "home_system": 1}
    quarantine = report["county_prefix_mismatch"]
    assert quarantine["available"] is True and quarantine["count"] == 1
    assert quarantine["items"][0]["radio_id"] == 5212345 and quarantine["items"][0]["alias_prefix"] == "57"
    # a dry run writes no suggestion
    assert _get(session, ids["none"]).agency_suggested is None


@requires_db
def test_the_quarantine_is_off_without_the_setting(session: Session) -> None:
    from zoneinfo import ZoneInfo

    from app.ingest import radio_alias_import as imp

    _seed(session)
    fmt, records = imp.read_records(b"radio_id,alias\n5212345,57-E1\n", tz=ZoneInfo("UTC"))
    plan = imp.plan(session, records, source_format=fmt, system_map={"*": "Alpha Net"})
    report = imp.build_report(session, plan)
    assert report["county_prefix_mismatch"]["available"] is False
    assert report["inference_preview"]["county_prefix"]["enabled"] is False


@requires_db
def test_a_commit_refreshes_the_named_radios(session: Session) -> None:
    from zoneinfo import ZoneInfo

    from app.ingest import radio_alias_commit as committer
    from app.ingest import radio_alias_import as imp

    assert committer.COMMIT_HOOKS["radio_inference"] is inference.after_import_commit
    ids = _seed(session)
    fmt, records = imp.read_records(b"radio_id,alias\n100001,ZZ-M9\n", tz=ZoneInfo("UTC"))
    plan = imp.plan(session, records, source_format=fmt, system_map={"*": "Alpha Net"})
    batch = imp.create_dry_run_batch(session, plan, sha256="0" * 64, filename=None, origin=None, created_by="t")
    session.commit()
    committer.commit(session, batch.id, by="tests")
    session.commit()
    radio = _get(session, ids["none"])
    assert (radio.alias, radio.agency_suggested, radio.kind_suggested) == ("ZZ-M9", "AGY_B", "mobile")
    assert (radio.agency_code, radio.kind) == (None, "unknown")
    # only the batch's radios were evaluated
    assert _get(session, ids["plain"]).agency_suggested is None


# ---- CLI -------------------------------------------------------------------------------


@requires_db
def test_the_cli(session: Session) -> None:
    from app.cli import app as cli

    ids = _seed(session)
    runner = CliRunner()
    out = runner.invoke(cli, ["radios", "infer", "--dry-run"])
    assert out.exit_code == 0, out.output
    assert "4 radios evaluated; 2 would change" in out.output
    assert "dry run" in out.output
    assert _get(session, ids["plain"]).agency_suggested is None
    out = runner.invoke(cli, ["radios", "infer", "--system", "Alpha Net"])
    assert out.exit_code == 0, out.output
    assert "2 changed" in out.output
    assert _get(session, ids["plain"]).agency_suggested == "AGY_A"
    assert runner.invoke(cli, ["radios", "infer", "--system", "Nope"]).exit_code != 0


# ---- lock order and chunking (alias-T12) ----------------------------------------------


def _writes_log():  # noqa: ANN202
    """Statements with their parameters and the transaction boundaries."""
    from contextlib import contextmanager

    from sqlalchemy import event

    from app.db import engine

    @contextmanager
    def logged():  # noqa: ANN202
        out: list[tuple[str, object]] = []

        def before(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001, PLR0913, ARG001
            out.append((" ".join(statement.lower().split()), parameters))

        def boundary(conn) -> None:  # noqa: ANN001, ARG001
            out.append(("-- end --", None))

        event.listen(engine, "before_cursor_execute", before)
        event.listen(engine, "commit", boundary)
        event.listen(engine, "rollback", boundary)
        try:
            yield out
        finally:
            event.remove(engine, "before_cursor_execute", before)
            event.remove(engine, "commit", boundary)
            event.remove(engine, "rollback", boundary)

    return logged()


def _transactions(log: list[tuple[str, object]]) -> list[list[tuple[str, object]]]:
    out: list[list[tuple[str, object]]] = [[]]
    for sql, params in log:
        if sql == "-- end --":
            out.append([])
        else:
            out[-1].append((sql, params))
    return [tx for tx in out if tx]


def _reversed_radios(session: Session, n: int) -> dict[int, int]:
    """``n`` radios whose ``radio_id`` order is the reverse of their row order; pk -> radio_id."""
    _seed(session)
    system = session.scalar(select(System).where(System.name == "Alpha Net"))
    radios = [
        Radio(system_id=system.id, radio_id=7_000_000 - i, alias=f"ZZ-E{i}", alias_source="talker")
        for i in range(n)
    ]
    session.add_all(radios)
    session.commit()
    return {r.id: r.radio_id for r in session.scalars(select(Radio))}


@requires_db
@pytest.mark.parametrize("commit", [True, False])
def test_writes_lock_and_update_in_radio_id_order_a_chunk_at_a_time(session: Session, commit: bool) -> None:
    """§5.2b: radio rows are taken in ascending ``radio_id`` (ingest's order), ``FOR NO KEY
    UPDATE``, at most ``chunk`` per locking statement; with ``commit`` one chunk per
    transaction, so a nightly run never holds more than a chunk of the live feed's radios."""
    radio_ids = _reversed_radios(session, 11)
    with _writes_log() as log:
        result = inference.run(session, ON, now=NOW, chunk=3, commit=commit)
        session.commit()
    assert result.changed == 14  # the eleven plus "plain", "medic" and "owned" from the seed
    locks: list[list[int]] = []
    updated: list[int] = []
    for tx in _transactions(log):
        tx_locks = [(sql, p) for sql, p in tx if sql.startswith("select") and "from radios" in sql and " for " in sql]
        if commit:
            assert len(tx_locks) <= 1, tx_locks  # one chunk per transaction
        for sql, params in tx_locks:
            assert "order by radios.radio_id, radios.id" in sql
            assert sql.endswith("for no key update")
            locks.append(sorted(next(iter(params.values()))))
        for sql, params in tx:
            if sql.startswith("update radios"):
                rows = params if isinstance(params, list | tuple) else [params]
                key = re.search(r"where radios\.id = %\((\w+)\)s", sql).group(1)
                ids = [r[key] for r in rows]
                assert [radio_ids[i] for i in ids] == sorted(radio_ids[i] for i in ids)
                updated.extend(ids)
    assert all(len(group) <= 3 for group in locks) and len(locks) == 5
    # across chunks too: every radio is written in ascending radio_id
    assert [radio_ids[i] for i in updated] == sorted(radio_ids[i] for i in updated)
    assert sorted(updated) == sorted(result.changed_ids)


@requires_db
def test_a_chunked_import_commit_runs_inference_in_chunks_after_it(session: Session, monkeypatch) -> None:  # noqa: ANN001
    """The post-commit hook keeps the import's one-chunk bound: after a chunked commit the
    suggestions are written in their own transactions, ``WRITE_CHUNK`` radios each."""
    from zoneinfo import ZoneInfo

    from app.ingest import radio_alias_commit as committer
    from app.ingest import radio_alias_import as imp

    radio_ids = _reversed_radios(session, 7)
    session.execute(Radio.__table__.update().values(alias=None, alias_source=None))
    session.commit()
    lines = "".join(f"{rid},ZZ-M{rid}\n" for rid in radio_ids.values())
    fmt, records = imp.read_records(("radio_id,alias\n" + lines).encode(), tz=ZoneInfo("UTC"))
    plan = imp.plan(session, records, source_format=fmt, system_map={"*": "Alpha Net"})
    batch = imp.create_dry_run_batch(session, plan, sha256="1" * 64, filename=None, origin=None, created_by="t")
    session.commit()
    monkeypatch.setattr(inference, "WRITE_CHUNK", 2)
    with _writes_log() as log:
        committer.commit(session, batch.id, by="tests", chunk=4)
    inference_tx = [
        tx
        for tx in _transactions(log)
        if any(sql.startswith("update radios") and "agency_suggested" in sql for sql, _ in tx)
    ]
    assert len(inference_tx) >= 5  # 11 radios, two per transaction
    for tx in inference_tx:
        (lock,) = [p for sql, p in tx if sql.startswith("select") and "from radios" in sql and " for " in sql]
        assert len(next(iter(lock.values()))) <= 2
        # never in the transaction that marked the batch committed
        assert not any("radio_import_batches" in sql and sql.startswith("update") and "status" in sql for sql, _ in tx)
    session.expire_all()
    stored = session.get(committer.RadioImportBatch, batch.id)
    assert stored.status == "committed"
    assert stored.report["inference"]["changed"] == len(radio_ids) - 1  # "owned" has an agency
    assert all(
        r.agency_suggested == "AGY_B" for r in session.scalars(select(Radio)) if r.agency_code is None
    )
