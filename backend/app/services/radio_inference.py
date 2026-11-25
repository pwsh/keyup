"""Suggest a radio's agency, kind and home system from its alias and id (P4).

**Suggestions only.**  Everything here writes the ``radios.*_suggested`` columns and
``radios.suggestion_meta`` — never ``agency_code``, ``kind`` or ``home_system_id``.  An admin
accepts a suggestion (:func:`accept`, which is what writes the real column) or rejects it
(:func:`reject`, remembered in ``suggestion_meta.rejected`` so it is never suggested again).

Two rules, both deployment data rather than code:

**Alias prefix rules** (``alias_prefix_rules``, Admin -> Radios)
    "an alias starting with ``prefix`` belongs to ``agency_code`` / is a ``kind`` radio",
    for one system or (``system_id`` NULL) every system.  Matching is on the normalised
    alias (:func:`app.services.alias_quality.normalise`: trimmed, inner whitespace
    collapsed, case-folded) starting with the normalised prefix.  Per field the most
    specific rule wins: the longest prefix, then a system's own rule over a global one.
    Two equally specific rules that disagree suggest nothing for that field.
    Confidence ``high`` when the alias came from the air or an operator (``talker`` /
    ``manual``), else ``medium`` (an imported, playlist or recorder alias).
**The county-prefix convention** (setting ``radio_id_county_prefix_enabled``, off by default)
    a seven-digit radio id starts with its home county's P25 system number
    (``radio_id_county_prefix_digits``, 2: ``5212345`` -> system 52).  Suggested for a
    radio filed without a home system (``home_system_id`` 0).  Confidence ``medium``, or
    ``low`` when the radio's alias carries a different county prefix
    (:func:`app.services.alias_quality.county_prefix_mismatch`).  ``rule_id`` is
    ``"county_prefix"``.

A suggestion only ever fills a gap: an agency for a radio with none, a kind for an
``unknown`` one, a home system for one filed without.  Once the gap is filled (by accepting,
or by an operator's edit) the next run clears the suggestion.

``suggestion_meta``::

    {"agency": {"rule_id": 3, "rule": "prefix 52-", "evidence": "...", "confidence": "high",
                "at": "2026-11-11T04:40:00+00:00"},
     "kind": {...}, "home_system": {...},
     "rejected": [{"field": "agency", "value": "EXFD", "rule_id": 3, "at": "...", "by": "..."}]}

Runs: ``keyup radios infer [--dry-run]`` (every radio); after an import commit
(:func:`after_import_commit`, registered in :data:`app.ingest.radio_alias_commit.COMMIT_HOOKS`,
the batch's radios); nightly in the worker for radios with no agency (and those still
carrying a suggestion, so stale ones are cleared); and after every prefix-rule change in
Admin -> Radios (every radio, so the rule's counts are live).  A dry-run import report's
``inference_preview`` section is :func:`import_preview`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, func, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session
from sqlalchemy.sql import bindparam

from app import activity
from app.models import AliasPrefixRule, Radio
from app.services import alias_quality as quality
from app.services.suspect_aliases import county_prefix_settings

if TYPE_CHECKING:
    from app.ingest.radio_alias_import import ImportPlan
    from app.models import RadioImportBatch

#: The fields a suggestion can be for, in display order.
FIELDS: tuple[str, ...] = ("agency", "kind", "home_system")
#: field -> the ``radios`` column holding the suggestion
SUGGESTED_COLUMN = {
    "agency": "agency_suggested",
    "kind": "kind_suggested",
    "home_system": "home_system_suggested",
}
#: field -> the ``radios`` column accepting it writes
TARGET_COLUMN = {"agency": "agency_code", "kind": "kind", "home_system": "home_system_id"}
#: ``rule_id`` of the county-prefix convention's suggestions
COUNTY_RULE = "county_prefix"
CONFIDENCES = ("high", "medium", "low")
#: alias sources that make a prefix match ``high`` confidence: the air, or an operator
STRONG_SOURCES = frozenset({"talker", "manual"})
#: radios read per statement
CHUNK = 5000
#: radios locked and written per chunk (per transaction when a run commits as it goes):
#: the same bound as an import commit's chunk (``radio_alias_commit.CHUNK_RADIOS``)
WRITE_CHUNK = 250
#: how many example ids an activity line or response keeps
EXAMPLES = 50


# ---------------------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    """One ``alias_prefix_rules`` row, as the evaluation needs it."""

    id: int
    system_id: int | None
    prefix: str
    agency_code: str | None
    kind: str | None

    @property
    def key(self) -> str:
        return quality.normalise(self.prefix)


def load_rules(session: Session) -> list[Rule]:
    return [
        Rule(r.id, r.system_id, r.prefix, r.agency_code, r.kind)
        for r in session.scalars(select(AliasPrefixRule).order_by(AliasPrefixRule.id))
    ]


def matching_rules(alias: str | None, system_id: int, rules: Iterable[Rule]) -> list[Rule]:
    """The rules whose prefix ``alias`` starts with, in ``system_id``'s scope."""
    key = quality.normalise(alias)
    if not key:
        return []
    return [
        rule
        for rule in rules
        if rule.key and (rule.system_id is None or rule.system_id == system_id) and key.startswith(rule.key)
    ]


def pick(field_name: str, candidates: Sequence[Rule]) -> Rule | None:
    """The rule that decides ``field_name`` (``agency`` or ``kind``), or ``None``.

    Longest prefix first, then a system's own rule over a global one; equally specific
    rules that disagree decide nothing.  Of several that agree, the oldest is cited.
    """
    attr = "agency_code" if field_name == "agency" else "kind"
    offered = [rule for rule in candidates if getattr(rule, attr)]
    if not offered:
        return None
    longest = max(len(rule.key) for rule in offered)
    top = [rule for rule in offered if len(rule.key) == longest]
    top = [rule for rule in top if rule.system_id is not None] or top
    if len({getattr(rule, attr) for rule in top}) != 1:
        return None
    return min(top, key=lambda rule: rule.id)


def county_home_system(radio_id: int | None, digits: int) -> int | None:
    """The home P25 system a seven-digit ``radio_id``'s leading ``digits`` name, else ``None``."""
    if radio_id is None or not 1 <= digits < quality.HEAD7:
        return None
    rid = str(radio_id)
    if len(rid) != quality.HEAD7:
        return None
    return int(rid[:digits]) or None


# ---------------------------------------------------------------------------------------
# evaluation
# ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """What the evaluation reads from the settings."""

    county_enabled: bool = False
    county_digits: int = 2

    @classmethod
    def from_settings(cls, settings: Any) -> Config:
        enabled, digits = county_prefix_settings(settings)
        return cls(enabled, digits)


@dataclass(frozen=True)
class Facts:
    """One radio, as far as the rules need to know."""

    pk: int
    system_id: int
    radio_id: int
    wacn: int
    home_system_id: int
    alias: str | None
    alias_source: str | None
    alias_confidence: str | None
    agency_code: str | None
    kind: str
    agency_suggested: str | None = None
    kind_suggested: str | None = None
    home_system_suggested: int | None = None
    meta: dict[str, Any] | None = None


FACT_COLUMNS = (
    Radio.id,
    Radio.system_id,
    Radio.radio_id,
    Radio.wacn,
    Radio.home_system_id,
    Radio.alias,
    Radio.alias_source,
    Radio.alias_confidence,
    Radio.agency_code,
    Radio.kind,
    Radio.agency_suggested,
    Radio.kind_suggested,
    Radio.home_system_suggested,
    Radio.suggestion_meta,
)


@dataclass(frozen=True)
class Suggestion:
    """One field's suggestion and why."""

    field: str
    value: str | int
    rule_id: int | str
    rule: str
    evidence: str
    confidence: str

    def meta(self, at: datetime) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule": self.rule,
            "evidence": self.evidence,
            "confidence": self.confidence,
            "at": at.isoformat(),
        }


def rejected(meta: dict[str, Any] | None, field_name: str, value: Any) -> bool:
    """Whether an admin already rejected ``value`` for ``field_name`` on this radio."""
    for item in (meta or {}).get("rejected") or []:
        if item.get("field") == field_name and str(item.get("value")) == str(value):
            return True
    return False


def suggest(facts: Facts, rules: Sequence[Rule], config: Config) -> dict[str, Suggestion]:
    """Every field a rule suggests for this radio (only gaps; never a rejected value)."""
    out: dict[str, Suggestion] = {}
    alias = quality.clean(facts.alias)
    wants = {"agency": facts.agency_code is None, "kind": facts.kind == "unknown"}
    if alias and any(wants.values()):
        candidates = matching_rules(alias, facts.system_id, rules)
        for name in ("agency", "kind"):
            if not wants[name]:
                continue
            rule = pick(name, candidates)
            if rule is None:
                continue
            value = rule.agency_code if name == "agency" else rule.kind
            assert value is not None
            if rejected(facts.meta, name, value):
                continue
            out[name] = Suggestion(
                field=name,
                value=value,
                rule_id=rule.id,
                rule=f"prefix {rule.prefix}",
                evidence=f"alias {alias!r} starts with {rule.prefix!r}"
                + ("" if rule.system_id is None else " (this system's rule)"),
                confidence="high" if facts.alias_source in STRONG_SOURCES else "medium",
            )
    if config.county_enabled and facts.home_system_id == 0:
        home = county_home_system(facts.radio_id, config.county_digits)
        if home is not None and not rejected(facts.meta, "home_system", home):
            lead = str(facts.radio_id)[: config.county_digits]
            other = quality.county_prefix_mismatch(alias, facts.radio_id, config.county_digits)
            out["home_system"] = Suggestion(
                field="home_system",
                value=home,
                rule_id=COUNTY_RULE,
                rule="county prefix",
                evidence=f"radio id {facts.radio_id} starts with {lead}"
                + (f"; but its alias names county {other}" if other else ""),
                confidence="low" if other else "medium",
            )
    return out


def _same(old: dict[str, Any] | None, new: Suggestion) -> bool:
    if not old:
        return False
    return all(old.get(key) == value for key, value in new.meta(datetime.min).items() if key != "at")


def next_state(facts: Facts, found: dict[str, Suggestion], at: datetime) -> dict[str, Any]:
    """The four suggestion columns this radio should hold (``suggestion_meta`` may be None)."""
    old = facts.meta or {}
    meta: dict[str, Any] = {}
    for name in FIELDS:
        suggestion = found.get(name)
        if suggestion is None:
            continue
        # Unchanged suggestions keep their time, so a re-run writes nothing.
        meta[name] = old[name] if _same(old.get(name), suggestion) else suggestion.meta(at)
    if old.get("rejected"):
        meta["rejected"] = old["rejected"]
    return {
        "agency_suggested": found["agency"].value if "agency" in found else None,
        "kind_suggested": found["kind"].value if "kind" in found else None,
        "home_system_suggested": found["home_system"].value if "home_system" in found else None,
        "suggestion_meta": meta or None,
    }


def _current(facts: Facts) -> dict[str, Any]:
    return {
        "agency_suggested": facts.agency_suggested,
        "kind_suggested": facts.kind_suggested,
        "home_system_suggested": facts.home_system_suggested,
        "suggestion_meta": facts.meta or None,
    }


def _ids_any(name: str, ids: list[int]) -> Any:
    return Radio.id == func.any(bindparam(name, ids, type_=ARRAY(BigInteger)))


def load_facts(
    session: Session,
    *,
    pks: Iterable[int] | None = None,
    system_id: int | None = None,
    nightly: bool = False,
) -> list[Facts]:
    """The radios to evaluate: ``pks`` (in chunks), or every radio (of ``system_id``).

    ``nightly`` narrows to radios with no agency, plus any radio still holding a
    suggestion (so one whose gap was filled since is cleared).
    """
    conds: list[Any] = []
    if system_id is not None:
        conds.append(Radio.system_id == system_id)
    if nightly:
        conds.append(
            or_(
                Radio.agency_code.is_(None),
                Radio.agency_suggested.isnot(None),
                Radio.kind_suggested.isnot(None),
                Radio.home_system_suggested.isnot(None),
            )
        )
    batches: list[list[Any]] = [[]]
    if pks is not None:
        ordered = sorted(set(pks))
        batches = [
            [_ids_any("inference_ids", ordered[start : start + CHUNK])]
            for start in range(0, len(ordered), CHUNK)
        ]
    out: list[Facts] = []
    for extra in batches:
        for row in session.execute(select(*FACT_COLUMNS).where(*conds, *extra).order_by(Radio.id)):
            out.append(Facts(*row))
    return out


@dataclass
class InferenceResult:
    """What a run evaluated and changed (or, in a dry run, would change)."""

    dry_run: bool = False
    radios: int = 0
    changed: int = 0
    #: radios holding a suggestion per field once the run is done
    suggested: Counter[str] = field(default_factory=Counter)
    #: ``(field, rule_id, value) -> radios``
    by_rule: Counter[tuple[str, Any, Any]] = field(default_factory=Counter)
    changed_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "radios": self.radios,
            "changed": self.changed,
            "suggested": {name: self.suggested.get(name, 0) for name in FIELDS},
            "by_rule": [
                {"field": name, "rule_id": rule_id, "value": value, "radios": n}
                for (name, rule_id, value), n in sorted(
                    self.by_rule.items(), key=lambda item: (FIELDS.index(item[0][0]), -item[1], str(item[0]))
                )
            ],
        }


def run(
    session: Session,
    settings: Any,
    *,
    pks: Iterable[int] | None = None,
    system_id: int | None = None,
    nightly: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    commit: bool = False,
    chunk: int | None = None,
) -> InferenceResult:
    """Evaluate the rules for the selected radios and store what changed.

    Writes only the four suggestion columns, only on radios whose suggestions differ.  The
    radios to change are written ``chunk`` (default :data:`WRITE_CHUNK`) at a time: each chunk locks its rows
    ``FOR NO KEY UPDATE`` in ascending ``radio_id`` — the order ingest takes them in (§5.2b
    in :mod:`app.db`) — re-reads and re-evaluates them under the lock, and updates them in
    that order.  With ``commit`` the session is committed after every chunk, so no
    transaction holds more than ``chunk`` radio rows; without it (the default) nothing is
    committed and the caller's transaction holds them all.  ``dry_run`` writes nothing.
    """
    at = now or datetime.now(UTC)
    rules = load_rules(session)
    config = Config.from_settings(settings)
    result = InferenceResult(dry_run=dry_run)
    changing: list[tuple[int, int]] = []  # (radio_id, pk)
    for facts in load_facts(session, pks=pks, system_id=system_id, nightly=nightly):
        result.radios += 1
        found = suggest(facts, rules, config)
        for name, suggestion in found.items():
            result.suggested[name] += 1
            result.by_rule[(name, suggestion.rule_id, suggestion.value)] += 1
        if next_state(facts, found, at) != _current(facts):
            changing.append((facts.radio_id, facts.pk))
    if dry_run:
        result.changed = len(changing)
        result.changed_ids = [pk for _, pk in sorted(changing, key=lambda item: item[1])]
        return result
    changing.sort()
    size = max(1, chunk or WRITE_CHUNK)
    for start in range(0, len(changing), size):
        group = [pk for _, pk in changing[start : start + size]]
        _write_chunk(session, group, rules, config, at, result)
        if commit:
            session.commit()
    result.changed_ids.sort()
    return result


def _write_chunk(
    session: Session,
    pks: list[int],
    rules: Sequence[Rule],
    config: Config,
    at: datetime,
    result: InferenceResult,
) -> None:
    """Lock ``pks`` in ``radio_id`` order, evaluate them again as they are now, write."""
    locked = list(
        session.execute(
            select(*FACT_COLUMNS)
            .where(_ids_any("inference_lock_ids", sorted(pks)))
            .order_by(Radio.radio_id, Radio.id)
            .with_for_update(key_share=True)  # FOR NO KEY UPDATE
        )
    )
    writes: list[dict[str, Any]] = []
    for row in locked:
        facts = Facts(*row)
        state = next_state(facts, suggest(facts, rules, config), at)
        if state != _current(facts):
            writes.append({"id": facts.pk, **state})
    if writes:
        # executemany runs the rows in list order: ascending radio_id, as locked
        session.execute(update(Radio), writes)
        session.flush()
    result.changed += len(writes)
    result.changed_ids.extend(w["id"] for w in writes)


# ---------------------------------------------------------------------------------------
# accept / reject
# ---------------------------------------------------------------------------------------


@dataclass
class DecisionResult:
    """What :func:`accept` / :func:`reject` did."""

    action: str
    radios: int = 0
    by_field: Counter[str] = field(default_factory=Counter)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "radios": self.radios,
            "by_field": {name: self.by_field.get(name, 0) for name in FIELDS},
            "skipped": self.skipped[:EXAMPLES],
            "skipped_count": len(self.skipped),
        }


def _targets(
    session: Session, *, ids: list[int] | None, rule_id: int | str | None, fields: Sequence[str]
) -> list[Radio]:
    """The radios a decision is about, locked ``FOR UPDATE`` in ascending ``radio_id``."""
    stmt = select(Radio).order_by(Radio.radio_id, Radio.id).with_for_update()  # ingest's order
    if ids is not None:
        stmt = stmt.where(_ids_any("decision_ids", sorted(set(ids))))
    if rule_id is not None:
        stmt = stmt.where(
            or_(
                *(
                    func.jsonb_extract_path_text(Radio.suggestion_meta, name, "rule_id") == str(rule_id)
                    for name in fields
                )
            )
        )
    return list(session.scalars(stmt))


def _cites(radio: Radio, name: str, rule_id: int | str | None) -> bool:
    if getattr(radio, SUGGESTED_COLUMN[name]) is None:
        return False
    if rule_id is None:
        return True
    cited = ((radio.suggestion_meta or {}).get(name) or {}).get("rule_id")
    return str(cited) == str(rule_id)


def _clear(radio: Radio, name: str, meta: dict[str, Any]) -> None:
    setattr(radio, SUGGESTED_COLUMN[name], None)
    meta.pop(name, None)


def _decide(
    session: Session,
    action: str,
    *,
    ids: list[int] | None,
    rule_id: int | str | None,
    fields: Sequence[str] | None,
    by: str,
    now: datetime | None,
) -> DecisionResult:
    if (ids is None) == (rule_id is None):
        raise ValueError("give either ids or rule_id")
    names = [name for name in FIELDS if name in set(fields or FIELDS)]
    at = (now or datetime.now(UTC)).isoformat()
    result = DecisionResult(action=action)
    for radio in _targets(session, ids=ids, rule_id=rule_id, fields=names):
        meta = dict(radio.suggestion_meta or {})
        touched = False
        for name in names:
            if not _cites(radio, name, rule_id):
                continue
            value = getattr(radio, SUGGESTED_COLUMN[name])
            cited = (meta.get(name) or {}).get("rule_id")
            if action == "accept":
                if name == "home_system":
                    clash = session.scalar(
                        select(Radio.id).where(
                            Radio.system_id == radio.system_id,
                            Radio.radio_id == radio.radio_id,
                            Radio.wacn == radio.wacn,
                            Radio.home_system_id == value,
                            Radio.id != radio.id,
                        )
                    )
                    if clash is not None:
                        result.skipped.append(
                            {
                                "id": radio.id,
                                "field": name,
                                "reason": f"radio {clash} already has home system {value}: merge them",
                            }
                        )
                        continue
                setattr(radio, TARGET_COLUMN[name], value)
            else:
                meta["rejected"] = [
                    *(meta.get("rejected") or []),
                    {"field": name, "value": value, "rule_id": cited, "at": at, "by": by},
                ]
            _clear(radio, name, meta)
            result.by_field[name] += 1
            touched = True
        if touched:
            radio.suggestion_meta = meta or None
            result.radios += 1
            result.ids.append(radio.id)
    session.flush()
    if result.radios:
        counts = ", ".join(f"{n} {name}" for name, n in result.by_field.items() if n)
        activity.record(
            session,
            source="system",
            level="info",
            kind=f"radio.suggestions_{action}ed",
            message=f"{action.capitalize()}ed suggestions on {result.radios} radio(s): {counts}",
            meta={
                "by": by,
                "rule_id": rule_id,
                "fields": names,
                "by_field": dict(result.by_field),
                "ids": result.ids[:EXAMPLES],
                "count": result.radios,
            },
        )
    return result


def accept(
    session: Session,
    *,
    ids: list[int] | None = None,
    rule_id: int | str | None = None,
    fields: Sequence[str] | None = None,
    by: str,
    now: datetime | None = None,
) -> DecisionResult:
    """Write the suggested value into the real column and clear the suggestion.

    The radios are ``ids``, or every radio whose suggestion for one of ``fields`` cites
    ``rule_id``; ``fields`` defaults to all three.  A home system is not accepted where the
    radio's id is already filed with that home system on another row (the two are one radio
    to merge, not a column to set): that radio is listed under ``skipped``.  Does not commit.
    """
    return _decide(session, "accept", ids=ids, rule_id=rule_id, fields=fields, by=by, now=now)


def reject(
    session: Session,
    *,
    ids: list[int] | None = None,
    rule_id: int | str | None = None,
    fields: Sequence[str] | None = None,
    by: str,
    now: datetime | None = None,
) -> DecisionResult:
    """Clear the suggestion and remember it in ``suggestion_meta.rejected``: the same value
    is never suggested for that field of that radio again.  Does not commit."""
    return _decide(session, "reject", ids=ids, rule_id=rule_id, fields=fields, by=by, now=now)


# ---------------------------------------------------------------------------------------
# counts for the Admin panel
# ---------------------------------------------------------------------------------------


def rule_counts(session: Session, rules: Sequence[Rule] | None = None) -> dict[Any, dict[str, int]]:
    """Per rule id: ``matching`` (radios whose alias the prefix matches, in scope, whatever
    they already hold) and ``suggested`` (radios whose current suggestion cites it).  The
    county convention's ``suggested`` is under :data:`COUNTY_RULE`."""
    rules = load_rules(session) if rules is None else rules
    counts: dict[Any, dict[str, int]] = {rule.id: {"matching": 0, "suggested": 0} for rule in rules}
    counts[COUNTY_RULE] = {"matching": 0, "suggested": 0}
    if rules:
        for system_id, alias in session.execute(
            select(Radio.system_id, Radio.alias).where(Radio.alias.isnot(None))
        ):
            for rule in matching_rules(alias, system_id, rules):
                counts[rule.id]["matching"] += 1
    for (meta,) in session.execute(select(Radio.suggestion_meta).where(Radio.suggestion_meta.isnot(None))):
        cited = {(meta.get(name) or {}).get("rule_id") for name in FIELDS} - {None}
        for rule_id in cited:
            if rule_id in counts:
                counts[rule_id]["suggested"] += 1
    return counts


# ---------------------------------------------------------------------------------------
# import hooks
# ---------------------------------------------------------------------------------------


def _settings(session: Session) -> Any:
    from app import runtime_settings  # noqa: PLC0415 - runtime_settings imports the world
    from app.config import get_settings  # noqa: PLC0415

    return runtime_settings.effective_settings(session, base=get_settings())


def import_preview(session: Session, plan: ImportPlan) -> dict[str, Any]:
    """The dry-run report's ``inference_preview``: what each rule would suggest for the
    list's matched radios once the list's aliases are applied.  Reads only."""
    final: dict[int, tuple[str | None, str, str | None]] = {}
    pks: set[int] = set()
    for row in plan.rows:  # in list order, as a commit applies them
        for pk, outcome, _reason, _alias, _source in row.decisions:
            pks.add(pk)
            if outcome == "applied":
                final[pk] = (quality.clean(row.record.alias), "import", row.record.confidence)
    rules = load_rules(session)
    config = Config.from_settings(_settings(session))
    by_rule: Counter[tuple[str, Any, Any]] = Counter()
    radios_with: Counter[str] = Counter()
    new: Counter[str] = Counter()
    for facts in load_facts(session, pks=pks) if pks else []:
        if facts.pk in final:
            alias, source, confidence = final[facts.pk]
            facts = replace(facts, alias=alias, alias_source=source, alias_confidence=confidence)
        for name, suggestion in suggest(facts, rules, config).items():
            by_rule[(name, suggestion.rule_id, suggestion.value)] += 1
            radios_with[name] += 1
            if getattr(facts, SUGGESTED_COLUMN[name]) != suggestion.value:
                new[name] += 1
    rule_text = {rule.id: rule.prefix for rule in rules}
    return {
        "note": "suggestions only: nothing is accepted until an admin does so on the Radios page",
        "radios": len(pks),
        "rules": len(rules),
        "county_prefix": {"enabled": config.county_enabled, "digits": config.county_digits},
        "would_suggest": {name: radios_with.get(name, 0) for name in FIELDS},
        "new_suggestions": {name: new.get(name, 0) for name in FIELDS},
        "items": [
            {
                "field": name,
                "rule_id": rule_id,
                "rule": "county prefix" if rule_id == COUNTY_RULE else f"prefix {rule_text.get(rule_id)}",
                "value": value,
                "radios": n,
            }
            for (name, rule_id, value), n in sorted(
                by_rule.items(), key=lambda item: (FIELDS.index(item[0][0]), -item[1], str(item[0]))
            )
        ],
    }


#: how many examples the import report's county-prefix quarantine list keeps
QUARANTINE_CAP = 500


def import_county_mismatch(session: Session, plan: ImportPlan) -> dict[str, Any]:
    """The dry-run report's ``county_prefix_mismatch``: list rows whose alias carries a
    county prefix other than the radio id's (only with the county-prefix convention on)."""
    config = Config.from_settings(_settings(session))
    if not config.county_enabled:
        return {
            "available": False,
            "note": "needs the county-prefix convention (radio_id_county_prefix_enabled)",
        }
    items: list[dict[str, Any]] = []
    for row in plan.rows:
        if row.status in ("rejected", "skipped"):
            continue
        record = row.record
        other = quality.county_prefix_mismatch(record.alias, record.radio_id, config.county_digits)
        if other:
            items.append(
                {
                    "line_no": record.line_no,
                    "radio_id": record.radio_id,
                    "alias": record.alias,
                    "alias_prefix": other,
                    "id_prefix": str(record.radio_id)[: config.county_digits],
                    "status": row.status,
                }
            )
    return {"digits": config.county_digits, "count": len(items), "items": items[:QUARANTINE_CAP]}


def _batch_radios(batch: RadioImportBatch) -> set[int]:
    report = batch.report or {}
    columns = list(report.get("row_columns") or [])
    if "radio_pk" not in columns:
        return set()
    at = columns.index("radio_pk")
    return {int(line[at]) for line in report.get("row_detail") or [] if line[at] is not None}


def after_import_commit(session: Session, batch: RadioImportBatch, *, commit: bool = False) -> None:
    """:data:`app.ingest.radio_alias_commit.COMMIT_HOOKS` entry: re-evaluate the radios the
    committed list named.

    ``commit`` (a chunked import commit): :data:`WRITE_CHUNK` radios per transaction, each
    committed, like the import's own chunks; the batch's ``inference`` summary is written
    last, under the batch row's lock.  Otherwise everything runs in the caller's transaction.
    """
    pks = _batch_radios(batch)
    if not pks:
        return
    batch_id = batch.id
    result = run(session, _settings(session), pks=pks, commit=commit)
    if result.changed:
        if commit:
            from app.models import RadioImportBatch  # noqa: PLC0415 - typing-only import above

            batch = session.scalar(
                select(RadioImportBatch)
                .where(RadioImportBatch.id == batch_id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
            if batch is None:
                return
        batch.report = {**(batch.report or {}), "inference": result.as_dict()}


__all__ = [
    "CONFIDENCES",
    "COUNTY_RULE",
    "FIELDS",
    "SUGGESTED_COLUMN",
    "TARGET_COLUMN",
    "Config",
    "DecisionResult",
    "Facts",
    "InferenceResult",
    "Rule",
    "Suggestion",
    "accept",
    "after_import_commit",
    "county_home_system",
    "import_county_mismatch",
    "import_preview",
    "load_facts",
    "load_rules",
    "matching_rules",
    "next_state",
    "pick",
    "reject",
    "rule_counts",
    "run",
    "suggest",
]
