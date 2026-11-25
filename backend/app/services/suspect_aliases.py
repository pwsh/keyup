"""The suspect-alias report (P8): radios whose stored alias deserves an operator's look.

Computed on demand over the whole ``radios`` table — a few queries and a pass in Python,
well under a second at 16k radios (``EXPLAIN`` notes in :func:`evaluate`) — and read-only:
nothing here writes.  Served admin-only at ``GET /api/admin/radios/suspect-aliases``
(and ``.csv``), by ``keyup radios suspect-aliases``, and as the ``?flag=`` filter of the
Radios page.  The per-value tests are :mod:`app.services.alias_quality`'s, so the report,
the promotion job and the importer agree on what "not a name" means.

The rules (:data:`RULES`):

``head7``
    the alias may be the first seven characters of a longer one: its confidence says so,
    or it is seven characters long, not an on-air (``full``) value, and another radio in
    the same system has a longer alias that starts with it (``left(b.alias, 7) = a.alias``,
    case-insensitive).  A truncating list's value waiting for the full one.
``corrupt_chars``
    ``?``, ``~`` or ``*`` — an unreadable or bit-errored character.
``numeric_only``
    digits and separators only: a unit number, not a name.
``equals_radio_id``
    the alias is the radio's own id.
``shared_alias``
    more than ``suspect_shared_alias_min`` (10) different radio ids in the system carry the
    same alias (normalised): a console or position name, or a fleet default.
``county_prefix_mismatch``
    only while the county-prefix convention is on (``radio_id_county_prefix_enabled``, P4):
    the alias starts with a county number other than the radio id's.  Off, the rule is
    reported as unavailable with count 0.
``test_keyword``
    the alias contains one of ``suspect_test_keywords`` (``TEST``).
``conflicting_talker``
    the radio's on-air talker aliases disagree: over the talker candidates in the
    promotion's consensus window, :func:`app.services.alias_promotion.consensus` finds no
    winner because the top value is below ``alias_promote_min_share`` (or two values tie
    with at least ``alias_promote_min_sightings`` each).  Such a radio usually has no alias
    at all — promotion stopped — which is why this rule looks past ``radios.alias``.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

from sqlalchemy import BigInteger, and_, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import bindparam

from app.models import Radio, RadioAliasCandidate, System
from app.services import alias_quality as quality
from app.services.alias_promotion import SOURCE as TALKER_SOURCE
from app.services.alias_promotion import consensus

#: Every rule, in the order the report lists them.
RULES: tuple[str, ...] = (
    "head7",
    "corrupt_chars",
    "numeric_only",
    "equals_radio_id",
    "shared_alias",
    "county_prefix_mismatch",
    "test_keyword",
    "conflicting_talker",
)

#: The rules as a type, for the API's query parameters and response models.
SuspectRule = Literal[
    "head7",
    "corrupt_chars",
    "numeric_only",
    "equals_radio_id",
    "shared_alias",
    "county_prefix_mismatch",
    "test_keyword",
    "conflicting_talker",
]
assert get_args(SuspectRule) == RULES  # noqa: S101 - import-time drift guard

#: One line per rule for the report's header, the CLI and the Admin panel.
RULE_LABELS: dict[str, str] = {
    "head7": "Possibly truncated to 7 characters",
    "corrupt_chars": "Unreadable characters (? ~ *)",
    "numeric_only": "Digits only",
    "equals_radio_id": "Alias is the radio id",
    "shared_alias": "Shared by many radios",
    "county_prefix_mismatch": "County prefix differs from the id's",
    "test_keyword": "Test-radio keyword",
    "conflicting_talker": "Conflicting on-air aliases",
}

#: The CSV's header.
CSV_COLUMNS: tuple[str, ...] = (
    "radio_pk",
    "system_id",
    "system",
    "radio_id",
    "wacn",
    "home_system_id",
    "alias",
    "alias_source",
    "alias_confidence",
    "call_count",
    "last_seen_at",
    "rules",
    "details",
)


@dataclass
class SuspectResult:
    """What :func:`evaluate` found: ``flags[radio_pk][rule] = detail``."""

    flags: dict[int, dict[str, str]] = field(default_factory=dict)
    #: whether each rule ran (``county_prefix_mismatch`` needs its setting; an empty keyword
    #: list switches ``test_keyword`` off), and why not
    available: dict[str, bool] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)

    def flag(self, radio_pk: int, rule: str, detail: str) -> None:
        self.flags.setdefault(radio_pk, {})[rule] = detail

    def counts(self) -> dict[str, int]:
        totals = dict.fromkeys(RULES, 0)
        for rules in self.flags.values():
            for rule in rules:
                totals[rule] += 1
        return totals

    def matching(self, rules: Iterable[str] | None = None) -> list[int]:
        """The flagged radio pks, those with any of ``rules`` when given, sorted."""
        wanted = set(rules or ())
        return sorted(pk for pk, flagged in self.flags.items() if not wanted or wanted.intersection(flagged))


def county_prefix_settings(settings: Any) -> tuple[bool, int]:
    """``(enabled, digits)`` of the P4 county-prefix convention.

    The two runtime settings are P4's (:mod:`app.services.radio_inference` reads them through
    this function too).  Read defensively: a settings object without them (a test's
    namespace) means the convention is off.
    """
    enabled = bool(getattr(settings, "radio_id_county_prefix_enabled", False))
    try:
        digits = int(getattr(settings, "radio_id_county_prefix_digits", 2) or 2)
    except (TypeError, ValueError):
        digits = 2
    return enabled, digits


def _norm_sql(column: Any) -> Any:
    """:func:`alias_quality.normalise` in SQL: trimmed, inner whitespace collapsed, lower."""
    return func.lower(func.regexp_replace(func.btrim(column), r"\s+", " ", "g"))


def evaluate(
    session: Session,
    settings: Any,
    *,
    system_id: int | None = None,
    now: datetime | None = None,
) -> SuspectResult:
    """Every rule over every radio (of ``system_id`` when given).

    Query cost, measured with ``EXPLAIN ANALYZE`` on 16k synthetic radios and 8.5k talker
    candidates (test database): the per-value pass is one sequential scan of ``radios``
    (≈2 ms); ``head7`` a hash join of the 7-character aliases against the longer ones'
    7-character heads (≈18 ms); ``shared_alias`` a sort + group aggregate (≈47 ms);
    ``conflicting_talker`` a sequential scan of ``radio_alias_candidates`` (≈2 ms).  The
    whole evaluation, Python included, took ≈270 ms.  Every query reads (nearly) the whole
    table, so no index would serve it better than the scan, and none is added.
    """
    result = SuspectResult()
    in_system = [Radio.system_id == system_id] if system_id is not None else []

    keywords = quality.parse_keywords(getattr(settings, "suspect_test_keywords", "TEST"))
    county_on, county_digits = county_prefix_settings(settings)
    result.available = dict.fromkeys(RULES, True)
    if not county_on:
        result.available["county_prefix_mismatch"] = False
        result.notes["county_prefix_mismatch"] = (
            "needs the county-prefix convention (radio_id_county_prefix_enabled)"
        )
    if not keywords:
        result.available["test_keyword"] = False
        result.notes["test_keyword"] = "no keywords set (suspect_test_keywords)"

    # ---- per value: one scan
    rows = session.execute(
        select(Radio.id, Radio.radio_id, Radio.alias, Radio.alias_confidence).where(
            Radio.alias.isnot(None), *in_system
        )
    )
    for pk, radio_id, alias, confidence in rows:
        if quality.clean(alias) is None:
            continue
        if confidence == "head7":
            result.flag(pk, "head7", "confidence head7")
        if quality.has_corrupt_chars(alias):
            chars = "".join(sorted({c for c in alias if c in quality.CORRUPT_CHARS}))
            result.flag(pk, "corrupt_chars", f"contains {chars}")
        if quality.is_numeric_only(alias):
            result.flag(pk, "numeric_only", "digits only")
        if quality.equals_radio_id(alias, radio_id):
            result.flag(pk, "equals_radio_id", f"alias is the radio id {radio_id}")
        if keywords:
            word = quality.find_test_keyword(alias, keywords)
            if word:
                result.flag(pk, "test_keyword", f"contains {word.upper()!r}")
        if county_on:
            prefix = quality.county_prefix_mismatch(alias, radio_id, county_digits)
            if prefix:
                result.flag(
                    pk,
                    "county_prefix_mismatch",
                    f"alias prefix {prefix}, radio id prefix {str(radio_id)[:county_digits]}",
                )

    # ---- head7: a 7-character alias that another radio's longer alias starts with
    a, b = aliased(Radio), aliased(Radio)
    head7 = (
        select(a.id, func.min(b.alias))
        .join(
            b,
            and_(
                b.system_id == a.system_id,
                b.id != a.id,
                func.length(b.alias) > quality.HEAD7,
                func.lower(func.left(b.alias, quality.HEAD7)) == func.lower(a.alias),
            ),
        )
        .where(
            a.alias.isnot(None),
            func.length(a.alias) == quality.HEAD7,
            a.alias_confidence.is_distinct_from("full"),
            *([a.system_id == system_id] if system_id is not None else []),
        )
        .group_by(a.id)
    )
    for pk, longer in session.execute(head7):
        result.flag(pk, "head7", f"prefix of {longer!r}")

    # ---- shared_alias: one (normalised) alias on more than N radio ids in a system
    threshold = max(1, int(getattr(settings, "suspect_shared_alias_min", 10)))
    key = _norm_sql(Radio.alias)
    shared = (
        select(
            Radio.system_id.label("system_id"),
            key.label("key"),
            func.count(func.distinct(Radio.radio_id)).label("ids"),
        )
        .where(Radio.alias.isnot(None), *in_system)
        .group_by(Radio.system_id, key)
        .having(func.count(func.distinct(Radio.radio_id)) > threshold)
        .subquery()
    )
    for pk, ids in session.execute(
        select(Radio.id, shared.c.ids).join(
            shared,
            and_(shared.c.system_id == Radio.system_id, shared.c.key == _norm_sql(Radio.alias)),
        )
    ):
        result.flag(pk, "shared_alias", f"carried by {ids} radio ids")

    # ---- conflicting_talker: the on-air consensus finds no winner
    now = now or datetime.now(UTC)
    since = now - timedelta(days=max(1, int(settings.alias_promote_window_days)))
    min_sightings = max(1, int(settings.alias_promote_min_sightings))
    min_share = float(settings.alias_promote_min_share)
    by_radio: dict[int, list[tuple[str, int, datetime | None]]] = {}
    stmt = select(
        RadioAliasCandidate.radio_pk,
        RadioAliasCandidate.value,
        RadioAliasCandidate.sightings,
        RadioAliasCandidate.last_seen_at,
    ).where(RadioAliasCandidate.source == TALKER_SOURCE, RadioAliasCandidate.last_seen_at >= since)
    if system_id is not None:
        stmt = stmt.join(Radio, Radio.id == RadioAliasCandidate.radio_pk).where(Radio.system_id == system_id)
    for pk, value, sightings, last_seen in session.execute(stmt):
        by_radio.setdefault(pk, []).append((value, int(sightings), last_seen))
    for pk, candidates in by_radio.items():
        verdict = consensus(candidates, min_sightings=min_sightings, min_share=min_share)
        if verdict.reason == "conflicting" or (verdict.reason == "tie" and verdict.top >= min_sightings):
            values = len({quality.normalise(v) for v, n, _ in candidates if n > 0 and quality.is_eligible(v)})
            kind = "tie" if verdict.reason == "tie" else "top value"
            result.flag(
                pk,
                "conflicting_talker",
                f"{values} on-air values; {kind} {verdict.top} of {verdict.total} sightings"
                f" ({verdict.share:.0%}, needs {min_share:.0%})",
            )
    return result


def ids_any(ids: list[int]) -> Any:
    """``radios.id = ANY(:ids)`` — one array parameter however many radios are flagged."""
    return Radio.id == func.any(bindparam("suspect_ids", ids, type_=ARRAY(BigInteger)))


@dataclass
class ReportRow:
    radio: Radio
    system_name: str | None
    flags: dict[str, str]

    def as_dict(self) -> dict[str, Any]:
        r = self.radio
        return {
            "id": r.id,
            "system_id": r.system_id,
            "system_name": self.system_name,
            "radio_id": r.radio_id,
            "wacn": r.wacn,
            "home_system_id": r.home_system_id,
            "alias": r.alias,
            "alias_source": r.alias_source,
            "alias_confidence": r.alias_confidence,
            "call_count": r.call_count,
            "last_seen_at": r.last_seen_at,
            "rules": [rule for rule in RULES if rule in self.flags],
            "details": {rule: self.flags[rule] for rule in RULES if rule in self.flags},
        }


def load_rows(session: Session, result: SuspectResult, pks: list[int]) -> list[ReportRow]:
    """The radios behind ``pks`` with their system names, in the order given."""
    if not pks:
        return []
    found = {
        radio.id: (radio, name)
        for radio, name in session.execute(
            select(Radio, System.name).join(System, System.id == Radio.system_id).where(ids_any(pks))
        )
    }
    return [ReportRow(found[pk][0], found[pk][1], result.flags[pk]) for pk in pks if pk in found]


def summary(result: SuspectResult) -> list[dict[str, Any]]:
    """Per-rule counts with labels and availability, in :data:`RULES` order."""
    counts = result.counts()
    return [
        {
            "rule": rule,
            "label": RULE_LABELS[rule],
            "available": result.available.get(rule, True),
            "count": counts[rule],
            "note": result.notes.get(rule),
        }
        for rule in RULES
    ]


#: First characters a spreadsheet would read as a formula.
_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def _safe(value: Any) -> Any:
    """A CSV cell that cannot run as a spreadsheet formula (aliases come off the air)."""
    if isinstance(value, str) and value.startswith(_FORMULA_LEAD):
        return "'" + value
    return "" if value is None else value


def to_csv(rows: list[ReportRow]) -> str:
    """The report as CSV, header :data:`CSV_COLUMNS`, every flagged radio (no paging)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        item = row.as_dict()
        seen = item["last_seen_at"]
        writer.writerow(
            [
                item["id"],
                item["system_id"],
                _safe(item["system_name"]),
                item["radio_id"],
                item["wacn"],
                item["home_system_id"],
                _safe(item["alias"]),
                _safe(item["alias_source"]),
                _safe(item["alias_confidence"]),
                item["call_count"],
                seen.isoformat() if seen else "",
                ";".join(item["rules"]),
                _safe("; ".join(f"{rule}: {detail}" for rule, detail in item["details"].items())),
            ]
        )
    return buffer.getvalue()


__all__ = [
    "CSV_COLUMNS",
    "RULES",
    "RULE_LABELS",
    "ReportRow",
    "SuspectResult",
    "SuspectRule",
    "county_prefix_settings",
    "evaluate",
    "ids_any",
    "load_rows",
    "summary",
    "to_csv",
]
